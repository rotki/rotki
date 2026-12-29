import threading
import time
from dataclasses import replace
from http import HTTPStatus
from typing import TYPE_CHECKING
from unittest.mock import patch

import pytest
import requests

from rotkehlchen.api.v1.types import TaskName
from rotkehlchen.api.websockets.typedefs import WSMessageType
from rotkehlchen.assets.asset import Asset
from rotkehlchen.assets.utils import get_or_create_evm_token
from rotkehlchen.balances.historical import HistoricalBalancesManager
from rotkehlchen.chain.decoding.constants import CPT_GAS
from rotkehlchen.chain.evm.decoding.compound.v3.constants import CPT_COMPOUND_V3
from rotkehlchen.chain.evm.types import string_to_evm_address
from rotkehlchen.concurrency import TaskCancelledError
from rotkehlchen.constants import DAY_IN_SECONDS, HOUR_IN_SECONDS, ONE
from rotkehlchen.constants.assets import A_AAVE, A_BTC, A_ETH, A_EUR, A_LEND, A_USD, A_USDC
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.constants import HistoryMappingState
from rotkehlchen.db.evmtx import DBEvmTx
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import RemoteError
from rotkehlchen.errors.price import NoPriceForGivenTimestamp
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_checks import BucketStatus
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.types import (
    InvalidEventAmountIssuePayload,
    NegativeBalanceIssuePayload,
)
from rotkehlchen.history.events.structures.asset_movement import AssetMovement
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.history.events.structures.evm_event import EvmEvent
from rotkehlchen.history.events.structures.swap import create_swap_events
from rotkehlchen.history.events.structures.types import (
    HistoryEventSubType,
    HistoryEventType,
)
from rotkehlchen.history.price import PriceHistorian
from rotkehlchen.history.types import HistoricalPrice, HistoricalPriceOracle
from rotkehlchen.locations.constants import (
    LOCATION_BASE,
    LOCATION_BLOCKCHAIN,
    LOCATION_COINBASE,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
)
from rotkehlchen.tasks.historical_balances import process_historical_balances
from rotkehlchen.tasks.manager import HISTORICAL_BALANCE_PROCESSING_TASK_NAME
from rotkehlchen.tests.fixtures.messages import MockRotkiNotifier
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_error_response,
    assert_ok_async_response,
    assert_proper_sync_response_with_result,
    wait_for_async_task,
)
from rotkehlchen.tests.utils.constants import A_DASH
from rotkehlchen.tests.utils.factories import (
    make_ethereum_transaction,
    make_evm_address,
    make_evm_tx_hash,
)
from rotkehlchen.tests.utils.reconciliation import add_balance_bucket, track_blockchain_account
from rotkehlchen.types import (
    SPAM_PROTOCOL,
    AssetAmount,
    ChainID,
    EvmTransaction,
    Price,
    SupportedBlockchain,
    Timestamp,
    TimestampMS,
    TokenKind,
)
from rotkehlchen.utils.misc import timestamp_to_daystart_timestamp, ts_now, ts_sec_to_ms

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.globaldb.handler import GlobalDBHandler


@pytest.fixture(name='historical_price_oracles_order')
def fixture_historical_price_oracles_order(
        cryptocompare_historical_price_oracles_order: tuple,
) -> tuple:
    """Override to use CryptoCompare-first order for VCR cassette compatibility."""
    return cryptocompare_historical_price_oracles_order


START_TS = Timestamp(1672531200)
DAY_AFTER_START_TS = Timestamp(START_TS + DAY_IN_SECONDS)


@pytest.fixture(name='setup_historical_data')
def fixture_setup_historical_data(rotkehlchen_api_server: APIServer) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    events = [
        HistoryEvent(  # Day 1: Initial receive
            group_identifier='btc_receive_1',
            sequence_index=0,
            timestamp=ts_sec_to_ms(START_TS),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('2'),
            notes='Receive BTC',
        ),
        EvmEvent(  # ETH receive at same bucket as deposit
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + 3000)),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=A_ETH,
            amount=FVal('10'),
            location_label=(user_addy := make_evm_address()),
            notes='Receive ETH',
        ),
        HistoryEvent(  # Day 3: Partial spend
            group_identifier='btc_spend_1',
            sequence_index=2,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 2)),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('0.5'),
            notes='BTC partial spend',
        ),
        AssetMovement(
            timestamp=ts_sec_to_ms(day_3_ts := Timestamp(START_TS + DAY_IN_SECONDS * 2)),
            location=LOCATION_COINBASE,
            event_subtype=HistoryEventSubType.RECEIVE,
            asset=A_BTC,
            amount=ONE,
        ),
        AssetMovement(
            timestamp=ts_sec_to_ms(Timestamp(day_3_ts + 1)),
            location=LOCATION_COINBASE,
            event_subtype=HistoryEventSubType.SPEND,
            asset=A_BTC,
            amount=ONE,
        ),
        EvmEvent(  # Deposit into account (receive funds)
            tx_ref=make_evm_tx_hash(),
            sequence_index=1,
            timestamp=ts_sec_to_ms(day_3_ts),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.DEPOSIT,
            event_subtype=HistoryEventSubType.DEPOSIT_ASSET,
            asset=A_ETH,
            amount=FVal('0.5'),
            location_label=user_addy,
            notes='Deposit 0.5 ETH',
            address=make_evm_address(),
        ),
    ]
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=events,
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('resource', [
    'timestamphistoricalbalanceresource',
    'currenthistoricalbalanceresource',
    'historicalbalanceseriesresource',
    'historicalbalanceassetsresource',
    'historicalbalancesateventsresource',
    'historicalnetvalueresource',
])
def test_interrupted_balance_reads(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
        resource: str,
) -> None:
    """A cancelled full replay has written BTC but has yet to restore the ETH receipt."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.conn.read_ctx() as cursor:
        identifier, account = cursor.execute(
            "SELECT identifier, location_label FROM history_events WHERE asset='ETH' "
            'ORDER BY timestamp LIMIT 1',
        ).fetchone()

    def needs_processing() -> bool:
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, resource),
            json={
                'timestamphistoricalbalanceresource': {
                    'timestamp': DAY_AFTER_START_TS, 'group_by_account': True,
                },
                'currenthistoricalbalanceresource': {'location_label': account},
                'historicalbalanceseriesresource': {
                    'asset': 'ETH', 'location_label': account,
                    'from_timestamp': START_TS, 'to_timestamp': DAY_AFTER_START_TS,
                },
                'historicalbalanceassetsresource': {'location_label': account},
                'historicalbalancesateventsresource': {'event_identifiers': [identifier]},
                'historicalnetvalueresource': {
                    'from_timestamp': START_TS, 'to_timestamp': DAY_AFTER_START_TS,
                },
            }[resource],
        ))
        if resource == 'historicalbalancesateventsresource':
            result = result['entries'][str(identifier)]
        return result['processing_required']

    assert needs_processing() is False
    with (
        patch('rotkehlchen.tasks.historical_balances.METRICS_BATCH_SIZE', 1),
        patch('rotkehlchen.tasks.historical_balances.checkpoint', side_effect=TaskCancelledError),
        pytest.raises(TaskCancelledError),
    ):
        process_historical_balances(db, db.msg_aggregator)

    assert needs_processing() is True
    assert process_historical_balances(db, db.msg_aggregator)
    assert needs_processing() is False


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_balance(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={'timestamp': START_TS + DAY_IN_SECONDS * 2},
    )

    result = assert_proper_sync_response_with_result(response)
    assert result['processing_required'] is False
    assert result['entries']['BTC'] == '2.5'  # 2 - 0.5 + 1 (deposit to exchange, withdrawal not yet)  # noqa: E501
    assert result['entries']['ETH'] == '10.5'  # 10 + 0.5 (deposit into account)

    # try retrieving the balance of a day without event and
    # see that the balance of the previous day is used.
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={
            'timestamp': DAY_AFTER_START_TS,  # Day 2
            'async_query': True,
        },
    )
    task_id = assert_ok_async_response(response)
    outcome = wait_for_async_task(
        rotkehlchen_api_server,
        task_id,
    )
    # Balances(amount) should be same as day 1
    assert outcome['result']['processing_required'] is False
    assert outcome['result']['entries']['BTC'] == '2'
    assert outcome['result']['entries']['ETH'] == '10'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_asset_balance(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    """Test that the historical asset balance endpoint works correctly with both
    history events (from the setup_historical_data fixture) and also with an exchange trade.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=create_swap_events(
                timestamp=ts_sec_to_ms(DAY_AFTER_START_TS),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(asset=A_EUR, amount=FVal('3200.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('0.2')),
                group_identifier='tradeid',
            ),
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={
            'asset': 'BTC',
            'timestamp': START_TS + DAY_IN_SECONDS * 2,  # Day 3
        },
    )

    result = assert_proper_sync_response_with_result(response)
    assert result['processing_required'] is False
    assert result['entries']['BTC'] == '2.7'  # 2 - 0.5 + 1 (exchange deposit) + 0.2 (swap)


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_historical_balances_at_events(rotkehlchen_api_server: APIServer) -> None:
    """A page batch returns ordered, account-wide snapshots, including closed buckets."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    account, other_account = make_evm_address(), make_evm_address()
    identifiers = []
    with db.user_write() as cursor:
        for location, label, offset, sequence, event_type, subtype, amount, counterparty in (
            (LOCATION_BASE, account, 0, 0, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '2', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 0, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '3', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 0, 2, HistoryEventType.DEPOSIT, HistoryEventSubType.DEPOSIT_TO_PROTOCOL, '3', 'aave'),  # noqa: E501
            (LOCATION_ETHEREUM, other_account, 0, 3, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '99', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 10, 0, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '5', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 10, 1, HistoryEventType.SPEND, HistoryEventSubType.NONE, '5', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 20, 0, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '7', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 30, 0, HistoryEventType.SPEND, HistoryEventSubType.NONE, '100', None),  # noqa: E501
            (LOCATION_ETHEREUM, account, 40, 0, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '1', None),  # noqa: E501
            (LOCATION_ETHEREUM, other_account, 40, 1, HistoryEventType.RECEIVE, HistoryEventSubType.NONE, '1', None),  # noqa: E501
        ):
            identifier = DBHistoryEvents(db).add_history_event(
                write_cursor=cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=sequence,
                    timestamp=ts_sec_to_ms(Timestamp(START_TS + offset)),
                    location=location,
                    event_type=event_type,
                    event_subtype=subtype,
                    asset=A_ETH,
                    amount=FVal(amount),
                    location_label=label,
                    counterparty=counterparty,
                    address=label,
                ),
            )
            assert identifier is not None
            identifiers.append(identifier)

    url = api_url_for(rotkehlchen_api_server, 'historicalbalancesateventsresource')
    requested = [identifiers[4], identifiers[5], identifiers[4]]
    result = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': requested},
    ))
    assert result == {'entries': {
        str(identifier): {'processing_required': True, 'buckets': [], 'stop': None}
        for identifier in requested
    }}

    with db.user_write() as write_cursor:  # never processed and no stale marker
        write_cursor.execute(
            'DELETE FROM key_value_cache WHERE name = ?',
            (DBCacheStatic.STALE_BALANCES_FROM_TS.value,),
        )
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': requested},
    )) == result

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    result = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': requested},
    ))
    assert set(result['entries']) == {str(identifier) for identifier in requested}
    for identifier, wallet_balance in ((identifiers[4], '5'), (identifiers[5], '0')):
        entry = result['entries'][str(identifier)]
        assert entry['processing_required'] is False
        assert entry['stop'] is None
        assert sorted(entry['buckets'], key=lambda bucket: (bucket['location'], bucket['protocol'] or '')) == [  # noqa: E501
            {'location': 'base', 'protocol': None, 'balance': '2'},
            {'location': 'ethereum', 'protocol': None, 'balance': wallet_balance},
            {'location': 'ethereum', 'protocol': 'aave', 'balance': '3'},
        ]

    # the spend drives the wallet bucket negative: it and the later events of the same account
    # and asset report the stop, while earlier events and other accounts do not
    entries = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': identifiers[6:]},
    ))['entries']
    with db.conn.read_ctx() as cursor:
        group_identifier, issue_id = cursor.execute(
            'SELECT he.group_identifier, di.id FROM history_events he '
            'JOIN data_issues di ON di.event_identifier = he.identifier WHERE he.identifier = ?',
            (identifiers[7],),
        ).fetchone()
    stop = {
        'event_identifier': identifiers[7],
        'group_identifier': group_identifier,
        'issue_id': issue_id,
        'issue_kind': IssueKind.NEGATIVE_BALANCE.value,
    }
    assert [entries[str(identifier)]['stop'] for identifier in identifiers[6:]] == [None, stop, stop, None]  # noqa: E501


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_historical_balances_at_events_invalid_event_amount_stop(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Stops caused by a negative event amount link to the INVALID_EVENT_AMOUNT issue."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    account = make_evm_address()
    identifiers: list[int] = []
    with db.user_write() as cursor:
        for offset, event_type, amount in (
            (0, HistoryEventType.RECEIVE, '5'),
            (10, HistoryEventType.SPEND, '-1'),
            (20, HistoryEventType.RECEIVE, '2'),
        ):
            identifier = DBHistoryEvents(db).add_history_event(
                write_cursor=cursor,
                event=EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=ts_sec_to_ms(Timestamp(START_TS + offset)),
                    location=LOCATION_ETHEREUM,
                    event_type=event_type,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(amount),
                    location_label=account,
                    address=account,
                ),
            )
            assert identifier is not None
            identifiers.append(identifier)

    # Seed an older resolved NEGATIVE_BALANCE issue on the same event to verify the stop
    # links to the active INVALID_EVENT_AMOUNT issue instead.
    issues_manager = DataIssuesManager(db)
    old_issue_id = issues_manager.write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label=account,
        protocol=None,
        asset=A_ETH.identifier,
        payload=NegativeBalanceIssuePayload(
            event_identifier=identifiers[1],
            in_memory_negative_amount='-1',
            derived_balance_before_event='0',
        ),
        ts_start=ts_sec_to_ms(Timestamp(START_TS + 10)),
        ts_end=ts_sec_to_ms(Timestamp(START_TS + 10)),
    )
    issues_manager.resolve_manually(old_issue_id, note='superseded')

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    url = api_url_for(rotkehlchen_api_server, 'historicalbalancesateventsresource')
    entries = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': identifiers},
    ))['entries']

    with db.conn.read_ctx() as cursor:
        group_identifier, invalid_amount_issue_id = cursor.execute(
            'SELECT he.group_identifier, di.id FROM history_events he '
            'JOIN data_issues di ON di.event_identifier = he.identifier '
            'WHERE he.identifier = ? AND di.kind = ?',
            (identifiers[1], IssueKind.INVALID_EVENT_AMOUNT.value),
        ).fetchone()
    assert invalid_amount_issue_id != old_issue_id
    expected_stop = {
        'event_identifier': identifiers[1],
        'group_identifier': group_identifier,
        'issue_id': invalid_amount_issue_id,
        'issue_kind': IssueKind.INVALID_EVENT_AMOUNT.value,
    }
    assert [entries[str(identifier)]['stop'] for identifier in identifiers] == [
        None,
        expected_stop,
        expected_stop,
    ]

    # Dismiss the ETH issue and seed an OPEN issue of the same kind/event/location/label/protocol
    # for a different asset: asset scoping must prevent linking the other asset's open issue.
    issues_manager.dismiss(invalid_amount_issue_id)
    other_asset_issue_id = issues_manager.write_issue(
        kind=IssueKind.INVALID_EVENT_AMOUNT,
        location=LOCATION_ETHEREUM,
        location_label=account,
        protocol=None,
        asset=A_BTC.identifier,
        payload=InvalidEventAmountIssuePayload(
            event_identifier=identifiers[1],
            amount='-1',
        ),
        ts_start=ts_sec_to_ms(Timestamp(START_TS + 10)),
        ts_end=ts_sec_to_ms(Timestamp(START_TS + 10)),
    )
    assert other_asset_issue_id != invalid_amount_issue_id
    entries = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': [identifiers[1]]},
    ))['entries']
    assert entries[str(identifiers[1])]['stop'] == expected_stop

    # Even if the ETH issue is deleted, the stop must not fall back to the other asset's issue.
    with db.user_write() as cursor:
        cursor.execute('DELETE FROM data_issues WHERE id = ?', (invalid_amount_issue_id,))
    entries = assert_proper_sync_response_with_result(requests.post(
        url, json={'event_identifiers': [identifiers[1]]},
    ))['entries']
    assert entries[str(identifiers[1])]['stop'] == {
        'event_identifier': identifiers[1],
        'group_identifier': group_identifier,
        'issue_id': None,
        'issue_kind': IssueKind.INVALID_EVENT_AMOUNT.value,
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_reconciliation_report_invalid_event_amount_stop(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Reconciliation links negative-amount stops to their issue and reports the active stop's
    kind, even when an event alternates between an invalid negative amount and an overdraw.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    account = make_evm_address()
    track_blockchain_account(db, account, SupportedBlockchain.ETHEREUM)
    events: list[EvmEvent] = []
    identifiers: list[int] = []
    with db.user_write() as cursor:
        for offset, event_type, amount in (
            (0, HistoryEventType.RECEIVE, '1'),
            (10, HistoryEventType.SPEND, '-0.5'),
        ):
            event = EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(Timestamp(START_TS + offset)),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(amount),
                location_label=account,
                address=account,
            )
            identifier = DBHistoryEvents(db).add_history_event(
                write_cursor=cursor,
                event=event,
            )
            assert identifier is not None
            event.identifier = identifier
            events.append(event)
            identifiers.append(identifier)

    reconciliation_url = api_url_for(
        rotkehlchen_api_server,
        'historicalbalancesreconciliationresource',
    )
    overlay_url = api_url_for(
        rotkehlchen_api_server,
        'historicalbalancesateventsresource',
    )

    def _fetch_eth_bucket() -> dict:
        report = assert_proper_sync_response_with_result(requests.get(
            reconciliation_url,
            json={'location': LOCATION_ETHEREUM, 'location_label': account},
        ))
        return report['accounts'][0]['buckets'][0]

    def _fetch_overlay_stop() -> dict:
        entries = assert_proper_sync_response_with_result(requests.post(
            overlay_url,
            json={'event_identifiers': [identifiers[1]]},
        ))['entries']
        return entries[str(identifiers[1])]['stop']

    # Step 1: negative event amount stops the bucket with an INVALID_EVENT_AMOUNT issue.
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    issues_manager = DataIssuesManager(db)
    with db.conn.read_ctx() as cursor:
        invalid_amount_issue_id = cursor.execute(
            'SELECT id FROM data_issues WHERE event_identifier = ? AND kind = ?',
            (identifiers[1], IssueKind.INVALID_EVENT_AMOUNT.value),
        ).fetchone()[0]

    bucket = _fetch_eth_bucket()
    assert bucket['status'] == BucketStatus.BLOCKED
    assert bucket['issue_id'] == invalid_amount_issue_id
    assert bucket['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value
    assert bucket['stop']['event_identifier'] == identifiers[1]
    assert bucket['stop']['negative_amount'] == '-0.5'
    overlay_stop = _fetch_overlay_stop()
    assert overlay_stop['issue_id'] == invalid_amount_issue_id
    assert overlay_stop['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value

    # Step 2: user edits the event so it now overdraws the bucket (1 - 2 = -1).
    # Reprocessing creates a newer NEGATIVE_BALANCE issue and resolves the old one.
    events[1].amount = FVal('2')
    with db.user_write() as cursor:
        DBHistoryEvents(db).edit_history_event(
            write_cursor=cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    with db.conn.read_ctx() as cursor:
        neg_balance_issue_id = cursor.execute(
            'SELECT id FROM data_issues WHERE event_identifier = ? AND kind = ?',
            (identifiers[1], IssueKind.NEGATIVE_BALANCE.value),
        ).fetchone()[0]
    assert neg_balance_issue_id > invalid_amount_issue_id
    assert issues_manager.get_issue(invalid_amount_issue_id).state == IssueState.RESOLVED
    assert issues_manager.get_issue(neg_balance_issue_id).state == IssueState.OPEN

    bucket = _fetch_eth_bucket()
    assert bucket['issue_id'] == neg_balance_issue_id
    assert bucket['issue_kind'] == IssueKind.NEGATIVE_BALANCE.value
    assert bucket['stop']['negative_amount'] == '-1'
    overlay_stop = _fetch_overlay_stop()
    assert overlay_stop['issue_id'] == neg_balance_issue_id
    assert overlay_stop['issue_kind'] == IssueKind.NEGATIVE_BALANCE.value

    # Step 3: user edits the event back to a negative amount.
    # Reprocessing reopens the original INVALID_EVENT_AMOUNT issue in place (id stays older)
    # and resolves the stale NEGATIVE_BALANCE issue, so both views report the active cause.
    events[1].amount = FVal('-0.5')
    with db.user_write() as cursor:
        DBHistoryEvents(db).edit_history_event(
            write_cursor=cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    assert issues_manager.get_issue(invalid_amount_issue_id).state == IssueState.OPEN
    assert issues_manager.get_issue(neg_balance_issue_id).state == IssueState.RESOLVED

    bucket = _fetch_eth_bucket()
    assert bucket['issue_id'] == invalid_amount_issue_id
    assert bucket['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value
    assert bucket['stop']['negative_amount'] == '-0.5'
    overlay_stop = _fetch_overlay_stop()
    assert overlay_stop['issue_id'] == invalid_amount_issue_id
    assert overlay_stop['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value

    # Step 4: even if the user dismisses both issues and switches back to -0.5, the stop's own
    # issue_kind still identifies INVALID_EVENT_AMOUNT and links to invalid_amount_issue_id.
    issues_manager.dismiss(invalid_amount_issue_id)
    events[1].amount = FVal('2')
    with db.user_write() as cursor:
        DBHistoryEvents(db).edit_history_event(
            write_cursor=cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    issues_manager.dismiss(neg_balance_issue_id)

    events[1].amount = FVal('-0.5')
    with db.user_write() as cursor:
        DBHistoryEvents(db).edit_history_event(
            write_cursor=cursor,
            event=events[1],
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    assert issues_manager.get_issue(invalid_amount_issue_id).state == IssueState.DISMISSED
    assert issues_manager.get_issue(neg_balance_issue_id).state == IssueState.DISMISSED

    bucket = _fetch_eth_bucket()
    assert bucket['issue_id'] == invalid_amount_issue_id
    assert bucket['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value
    assert bucket['stop']['negative_amount'] == '-0.5'
    overlay_stop = _fetch_overlay_stop()
    assert overlay_stop['issue_id'] == invalid_amount_issue_id
    assert overlay_stop['issue_kind'] == IssueKind.INVALID_EVENT_AMOUNT.value


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_balance_with_filters(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Test that the historical balance endpoint correctly filters by location, location_label, and protocol."""  # noqa: E501
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    addr1, addr2 = make_evm_address(), make_evm_address()
    day2_ts, day3_ts = Timestamp(START_TS + DAY_IN_SECONDS), Timestamp(START_TS + DAY_IN_SECONDS * 2)  # noqa: E501
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(  # Day 1: Receive ETH on Ethereum (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('5'),
                location_label=addr1,
                address=addr1,
            ), EvmEvent(  # Day 1: Receive ETH on Ethereum (address 2)
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('4'),
                location_label=addr2,
                address=addr2,
            ), EvmEvent(  # Day 1: Receive ETH on Base (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_BASE,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('3'),
                location_label=addr1,
                address=addr1,
            ), EvmEvent(  # Day 1: Generate debt in Aave (address 1), received in the wallet
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                asset=A_ETH,
                amount=FVal('10'),
                location_label=addr1,
                address=addr1,
                counterparty='aave',
            ), EvmEvent(  # Day 1: Deposit ETH into Aave (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=1,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=addr1,
                address=addr1,
                counterparty='aave',
            ), EvmEvent(  # Day 2: Receive more ETH on Ethereum (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(day2_ts),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('2'),
                location_label=addr1,
                address=addr1,
            ), EvmEvent(  # Day 2: Generate debt in Compound (address 1), received in the wallet
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(day2_ts),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                asset=A_ETH,
                amount=FVal('6'),
                location_label=addr1,
                address=addr1,
                counterparty='compound',
            ), EvmEvent(  # Day 2: Deposit ETH into Compound (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=1,
                timestamp=ts_sec_to_ms(day2_ts),
                location=LOCATION_ETHEREUM,
                event_type=HistoryEventType.DEPOSIT,
                event_subtype=HistoryEventSubType.DEPOSIT_TO_PROTOCOL,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=addr1,
                address=addr1,
                counterparty='compound',
            ), EvmEvent(  # Day 3: Spend ETH on Base (address 1)
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(day3_ts),
                location=LOCATION_BASE,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal('1'),
                location_label=addr1,
                address=addr1,
            )],
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    for filters, expected_eth in (
        # Location filters
        ({'timestamp': START_TS, 'location': 'ethereum'}, '19'),  # 5 + 4 + 10 (debt)
        ({'timestamp': START_TS, 'location': 'base'}, '3'),
        ({'timestamp': START_TS, 'location': 'evm chains', 'location_scope': 'subtree'}, '22'),
        ({'timestamp': START_TS, 'location': 'total', 'location_scope': 'subtree'}, '22'),
        ({'timestamp': START_TS, 'location': 'ethereum', 'location_scope': 'subtree'}, '19'),
        ({'timestamp': START_TS, 'location': 'evm chains', 'location_scope': 'exact'}, None),
        # Location label filters
        ({'timestamp': START_TS, 'location_label': addr1}, '18'),  # 5 + 3 + 10 (debt)
        ({'timestamp': START_TS, 'location_label': addr2}, '4'),
        ({'timestamp': START_TS, 'location': 'ethereum', 'location_label': addr1}, '15'),  # 5 + 10
        # Protocol filters
        ({'timestamp': START_TS, 'protocol': 'aave'}, '1'),
        ({'timestamp': day2_ts, 'protocol': 'aave'}, '1'),
        ({'timestamp': day2_ts, 'protocol': 'compound'}, '1'),
        ({'timestamp': day2_ts, 'protocol': 'aave', 'location_label': addr1}, '1'),
        # Combined filters
        ({'timestamp': START_TS}, '22'),  # 5 + 4 + 3 + 10 (debt)
        ({'timestamp': day2_ts, 'location_label': addr1}, '26'),  # 5 + 2 + 3 + 10 + 6 (debts)
        ({'timestamp': day3_ts, 'location': 'base', 'location_label': addr1}, '2'),  # 3 - 1
        ({'timestamp': day3_ts}, '29'),  # 7 + 4 + 2 + 10 + 6 (debts)
        ({'timestamp': day3_ts, 'asset': 'ETH', 'location': 'ethereum', 'location_label': addr1}, '23'),  # 7 + 10 + 6 (debts)  # noqa: E501
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource'),
            json=filters,
        ))
        assert result['processing_required'] is False, f'Failed for filters: {filters}'
        if expected_eth is None:  # no balances at all
            assert 'entries' not in result, f'Failed for filters: {filters}'
        else:
            assert result['entries']['ETH'] == expected_eth, f'Failed for filters: {filters}'

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource'),
        json={'timestamp': day3_ts, 'group_by_account': True},
    ))
    expected_entries: list[dict[str, str | bool | None]] = [{
        'location': 'base',
        'location_label': addr1,
        'protocol': None,
        'asset': 'ETH',
        'amount': '2',
        'is_liability': False,
    }, {
        'location': 'ethereum',
        'location_label': addr2,
        'protocol': None,
        'asset': 'ETH',
        'amount': '4',
        'is_liability': False,
    }, {
        'location': 'ethereum',
        'location_label': addr1,
        'protocol': None,
        'asset': 'ETH',
        'amount': '21',  # 5 + 10 - 1 (aave) + 2 + 6 - 1 (compound)
        'is_liability': False,
    }, {
        'location': 'ethereum',
        'location_label': addr1,
        'protocol': 'aave',
        'asset': 'ETH',
        'amount': '1',
        'is_liability': False,
    }, {
        'location': 'ethereum',
        'location_label': addr1,
        'protocol': 'compound',
        'asset': 'ETH',
        'amount': '1',
        'is_liability': False,
    }]
    assert result['processing_required'] is False
    assert len(result['entries']) == len(expected_entries)
    for entry in expected_entries:
        assert entry in result['entries']

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource'),
        json={'timestamp': day3_ts, 'location_label': addr2, 'group_by_account': True},
    ))
    assert result['entries'] == [{
        'location': 'ethereum',
        'location_label': addr2,
        'protocol': None,
        'asset': 'ETH',
        'amount': '4',
        'is_liability': False,
    }]

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'currenthistoricalbalanceresource'),
        json={'location': 'base', 'location_label': addr1},
    ))
    assert result == {
        'processing_required': False,
        'stale': False,
        'entries': [{
            'location': 'base',
            'location_label': addr1,
            'protocol': None,
            'asset': 'ETH',
            'amount': '2',
            'is_liability': False,
        }],
    }

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalbalanceseriesresource'),
        json={
            'asset': 'ETH',
            'location_label': addr1,
            'location': 'ethereum',
            'from_timestamp': START_TS,
            'to_timestamp': day3_ts,
        },
    ))
    assert result == {
        'processing_required': False,
        'entries': [{
            'location': 'ethereum',
            'location_label': addr1,
            'protocol': None,
            'asset': 'ETH',
            'times': [START_TS, START_TS, START_TS, day2_ts, day2_ts, day2_ts],
            'values': ['5', '15', '14', '16', '22', '21'],
        }, {
            'location': 'ethereum',
            'location_label': addr1,
            'protocol': 'aave',
            'asset': 'ETH',
            'times': [START_TS],
            'values': ['1'],
        }, {
            'location': 'ethereum',
            'location_label': addr1,
            'protocol': 'compound',
            'asset': 'ETH',
            'times': [day2_ts],
            'values': ['1'],
        }],
    }

    validation_cases: tuple[tuple[str, dict[str, object], str], ...] = (
        (
            'timestamphistoricalbalanceresource',
            {'timestamp': START_TS, 'location_label': make_evm_address()},
            'Unknown location label',
        ),
        (
            'timestamphistoricalbalanceresource',
            {'timestamp': START_TS, 'protocol': 'idontexist'},
            'Unknown protocol',
        ),
        (
            'currenthistoricalbalanceresource',
            {'location_label': make_evm_address()},
            'Unknown location label',
        ),
        (
            'currenthistoricalbalanceresource',
            {'protocol': 'idontexist'},
            'Unknown protocol',
        ),
    )
    for resource_name, filters, error_msg in validation_cases:
        assert_error_response(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, resource_name),
                json=filters,
            ),
            contained_in_msg=error_msg,
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_balance_assets(rotkehlchen_api_server: APIServer) -> None:
    """Assets the account fully exited are listed, ignored and other accounts' assets are not.
    Unprocessed events are flagged and unknown location labels are rejected."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    addr1, addr2 = make_evm_address(), make_evm_address()
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(Timestamp(START_TS + idx)),
                location=location,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=asset,
                amount=ONE,
                location_label=label,
                address=label,
            ) for idx, (location, event_type, asset, label) in enumerate((
                (LOCATION_ETHEREUM, HistoryEventType.RECEIVE, A_ETH, addr1),
                (LOCATION_ETHEREUM, HistoryEventType.RECEIVE, A_BTC, addr1),
                (LOCATION_ETHEREUM, HistoryEventType.SPEND, A_BTC, addr1),  # fully exited
                (LOCATION_BASE, HistoryEventType.RECEIVE, A_EUR, addr1),
                (LOCATION_ETHEREUM, HistoryEventType.RECEIVE, A_DASH, addr1),
                (LOCATION_ETHEREUM, HistoryEventType.RECEIVE, A_USD, addr2),
            ))],
        )

    assert assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalbalanceassetsresource'),
        json={'location_label': addr1},
    )) == {'processing_required': True, 'entries': []}

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_DASH)

    for filters, expected in (
        ({'location_label': addr1}, ['BTC', 'ETH', 'EUR']),
        ({'location_label': addr1, 'location': 'ethereum'}, ['BTC', 'ETH']),
        ({'location_label': addr2}, ['USD']),
        ({'location_label': addr1, 'include_ignored': True}, ['BTC', 'DASH', 'ETH', 'EUR']),
    ):
        assert assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalbalanceassetsresource'),
            json=filters,
        )) == {'processing_required': False, 'entries': expected}, f'Failed for filters: {filters}'

    for payload, error_msg in (
        ({'location': 'ethereum'}, 'location_label'),
        ({'location_label': make_evm_address()}, 'Unknown location label'),
    ):
        assert_error_response(
            response=requests.post(
                api_url_for(rotkehlchen_api_server, 'historicalbalanceassetsresource'),
                json=payload,
            ),
            contained_in_msg=error_msg,
        )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_historical_balance_series_keeps_emptied_points(
        rotkehlchen_api_server: APIServer,
) -> None:
    """An emptied bucket keeps its zero point, so the series does not hold the last positive
    balance until the bucket is refilled. A range holding only the emptying event still returns
    that zero point, which ends a line started from the balance before the range."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    address = make_evm_address()
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(Timestamp(START_TS + offset)),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=A_ETH,
                amount=FVal(amount),
                location_label=address,
                address=address,
            ) for offset, event_type, amount in (
                (0, HistoryEventType.RECEIVE, 2),
                (DAY_IN_SECONDS, HistoryEventType.SPEND, 2),  # emptied
                (3 * DAY_IN_SECONDS, HistoryEventType.RECEIVE, 1),  # refilled
            )],
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    def query_series(from_ts: int, to_ts: int) -> requests.Response:
        return requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalbalanceseriesresource'),
            json={
                'asset': 'ETH',
                'location_label': address,
                'from_timestamp': from_ts,
                'to_timestamp': to_ts,
            },
        )

    assert assert_proper_sync_response_with_result(
        query_series(START_TS, START_TS + 3 * DAY_IN_SECONDS),
    ) == {
        'processing_required': False,
        'entries': [{
            'location': 'ethereum',
            'location_label': address,
            'protocol': None,
            'asset': 'ETH',
            'times': [START_TS, START_TS + DAY_IN_SECONDS, START_TS + 3 * DAY_IN_SECONDS],
            'values': ['2', '0', '1'],
        }],
    }
    assert assert_proper_sync_response_with_result(
        query_series(START_TS + DAY_IN_SECONDS, START_TS + 2 * DAY_IN_SECONDS),
    )['entries'] == [{
        'location': 'ethereum',
        'location_label': address,
        'protocol': None,
        'asset': 'ETH',
        'times': [START_TS + DAY_IN_SECONDS],
        'values': ['0'],
    }]


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_investigate_negative_stop(rotkehlchen_api_server: APIServer) -> None:
    """An untracked deposit of 10 offsets the withdrawal on chain, masking the stop."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    track_blockchain_account(db, address := make_evm_address())
    with db.user_write() as cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=cursor,
            history=[
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=TimestampMS((START_TS + idx) * 1000 + 123),
                    location=LOCATION_ETHEREUM,
                    event_type=kind,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal(amount),
                    location_label=address,
                )
                for idx, (kind, amount) in enumerate((
                    (HistoryEventType.RECEIVE, 5), (HistoryEventType.SPEND, 10),
                ))
            ],
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    with db.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.PENDING_DETECTION_FROM_TS.value,
        ))
        issue_id, event_id = cursor.execute(
            'SELECT id, event_identifier FROM data_issues WHERE kind=? AND location_label=?',
            (IssueKind.NEGATIVE_BALANCE, address),
        ).fetchone()

    node = rotki.chains_aggregator.ethereum.node_inquirer
    assert rotki.task_manager is not None
    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(node, 'get_blocknumber_by_time', side_effect=lambda ts: ts - START_TS + 1),
        patch.object(node, 'query_archive_balance', return_value=FVal(5)),
    ):
        rotki.task_manager.balance_investigations.run(lambda: False)

    attempt, = DataIssuesManager(db).get_issue(issue_id).auto_remediation_attempts
    assert attempt['outcome'] == 'diverged'
    assert attempt['divergence']['first_diverged']['event_identifier'] == event_id
    assert attempt['divergence']['first_diverged']['tracked_balance'] == '-5'
    assert attempt['divergence']['last_matching']['tracked_balance'] == '5'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_find_onchain_historical_balance_divergence(
        rotkehlchen_api_server: APIServer,
) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    user_address = make_evm_address()
    tx_hashes = [make_evm_tx_hash() for _ in range(8)]
    with db.user_write() as write_cursor:
        DBEvmTx(db).add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[
                EvmTransaction(
                    tx_hash=tx_hash,
                    chain_id=ChainID.ETHEREUM,
                    timestamp=Timestamp(START_TS + idx),
                    block_number=idx if idx >= 4 else idx + 1,
                    from_address=make_evm_address(),
                    to_address=user_address,
                    value=0,
                    gas=21000,
                    gas_price=1000000000,
                    gas_used=21000,
                    input_data=b'',
                    nonce=idx,
                )
                for idx, tx_hash in enumerate(tx_hashes)
            ],
            relevant_address=None,
        )
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=tx_hash,
                    sequence_index=0,
                    timestamp=TimestampMS((START_TS + idx) * 1000 + 123),
                    location=LOCATION_ETHEREUM,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=ONE,
                    location_label=user_address,
                    notes='Receive ETH',
                )
                for idx, tx_hash in enumerate(tx_hashes)
            ],
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    node_inquirer = rotki.chains_aggregator.ethereum.node_inquirer
    with (
        patch.object(
            node_inquirer,
            'query_archive_balance',
            side_effect=[FVal(9), FVal(1), FVal(5), FVal(7)],
        ) as balance_mock,
        patch.object(
            node_inquirer,
            'get_blocknumber_by_time',
            side_effect=AssertionError('transaction block number should be reused'),
        ),
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'onchainhistoricalbalancedivergenceresource',
            ),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
            },
        ))

    assert result['status'] == 'diverged'
    assert result['total_events'] == 7
    assert result['last_matching']['block_number'] == 4
    assert result['last_matching']['tracked_balance'] == '5'
    assert result['first_diverged']['block_number'] == 5
    assert result['first_diverged']['tracked_balance'] == '6'
    assert result['first_diverged']['onchain_balance'] == '7'
    assert result['first_diverged']['difference'] == '1'
    assert result['last_matching']['tx_hash'] == str(tx_hashes[4])
    assert result['first_diverged']['tx_hash'] == str(tx_hashes[5])
    assert result['first_diverged']['group_identifier'] != result['first_diverged']['tx_hash']
    assert [probe['event']['block_number'] for probe in result['probes']] == [7, 1, 4, 5]
    assert balance_mock.call_count == 4

    track_blockchain_account(db, user_address)
    with db.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name IN (?, ?)', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
            DBCacheStatic.PENDING_DETECTION_FROM_TS.value,
        ))
        db.set_static_cache(
            cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, Timestamp(42),
        )
    issue_id = DataIssuesManager(db).write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=LOCATION_ETHEREUM,
        location_label=user_address,
        asset=A_ETH.identifier,
        protocol=None,
        payload={'derived_balance': '8', 'observed_balance': '9', 'delta': '1',
                 'queried_at_ts': START_TS + 7, 'latest_event_identifier': None},
        ts_start=START_TS * 1000, ts_end=(START_TS + 7) * 1000,
    )
    url = api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource')
    payload = {
        'evm_chain': 'ethereum', 'address': user_address, 'asset': A_ETH.identifier,
        'issue_id': issue_id, 'to_timestamp': START_TS + 7,
    }
    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'query_archive_balance', return_value=FVal('8.000000001')),
    ):
        checked = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert checked['status'] == 'diverged_from_start'
        assert checked['tolerance'] == '0'
        stale = requests.post(url, json={**payload, 'to_timestamp': START_TS + 6})
        assert stale.status_code == HTTPStatus.CONFLICT
        assert 'Refresh the issue' in stale.json()['message']

        assert rotki.task_manager is not None
        rotki.task_manager.balance_investigations.run(lambda: False)

    detail_url = api_url_for(rotkehlchen_api_server, 'dataissueresource', issue_id=issue_id)
    detail = assert_proper_sync_response_with_result(requests.get(detail_url))
    attempt, = detail['auto_remediation_attempts']
    assert attempt['divergence'] == checked
    assert detail['state'] == IssueState.OPEN
    with db.user_write() as cursor:
        db.set_static_cache(cursor, DBCacheStatic.STALE_BALANCES_FROM_TS, '0')
    detail = assert_proper_sync_response_with_result(requests.get(detail_url))
    attempt, = detail['auto_remediation_attempts']
    assert attempt['outcome'] == 'stale'
    assert 'divergence' not in attempt
    for endpoint in (
        'dataissuedismissresource', 'dataissuereopenresource',
        'dataissueresolvemanuallyresource', 'dataissuereopenresource',
    ):
        updated = assert_proper_sync_response_with_result(requests.patch(
            api_url_for(rotkehlchen_api_server, endpoint, issue_id=issue_id),
            json={'note': 'Checked'} if endpoint == 'dataissueresolvemanuallyresource' else {},
        ))
        attempt, = updated['auto_remediation_attempts']
        assert attempt['outcome'] == 'stale'
        assert 'divergence' not in attempt
    with db.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
        ))

    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'query_archive_balance', side_effect=RemoteError(
            'provider details', cause=FailureCause.RATE_LIMITED,
        )),
    ):
        failed = requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={'evm_chain': 'ethereum', 'address': user_address, 'asset': A_ETH.identifier},
        )
    assert failed.status_code == HTTPStatus.CONFLICT
    assert failed.json()['cause'] == FailureCause.RATE_LIMITED
    assert failed.json()['result']['code'] == 'archive_data_unavailable'
    assert 'at block 7' in failed.json()['message']
    assert 'provider details' not in failed.json()['message']

    # A later correction must not hide the divergence when investigating an earlier issue.
    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'query_archive_balance', return_value=FVal(8)),
    ):
        latest = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={'evm_chain': 'ethereum', 'address': user_address, 'asset': A_ETH.identifier},
        ))
    assert latest['status'] == 'no_divergence'

    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(
            node_inquirer,
            'query_archive_balance',
            side_effect=[FVal(7), FVal(1), FVal(3), FVal(5)],
        ) as bounded_mock,
    ):
        bounded = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
                'to_timestamp': START_TS + 5,
            },
        ))
    assert bounded['status'] == 'diverged'
    assert bounded['total_events'] == 5
    assert bounded['last_matching']['block_number'] == 4
    assert bounded['first_diverged']['block_number'] == 5
    assert bounded['first_diverged']['tracked_balance'] == '6'
    assert bounded['first_diverged']['difference'] == '1'
    assert [probe['event']['block_number'] for probe in bounded['probes']] == [5, 1, 3, 4]
    assert bounded_mock.call_count == 4

    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(
            node_inquirer,
            'query_archive_balance',
            side_effect=AssertionError('no checkpoints should require no archive queries'),
        ),
    ):
        empty = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
                'to_timestamp': START_TS - 1,
            },
        ))
    assert empty['status'] == 'no_checkpoints'
    assert empty['total_events'] == 0
    assert empty['first_diverged'] is None
    assert empty['last_matching'] is None
    assert empty['probes'] == []

    # Period starting after a discrepancy already exists stops immediately.
    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'get_blocknumber_by_time', return_value=5) as block_mock,
        patch.object(node_inquirer, 'query_archive_balance', return_value=FVal(7)) as query_mock,
    ):
        before_period = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
                'from_timestamp': START_TS + 6,
            },
        ))
    assert before_period['status'] == 'diverged_before_period'
    assert before_period['total_events'] == 2
    assert before_period['last_matching'] is None
    assert before_period['first_diverged']['event_identifier'] is None
    assert before_period['first_diverged']['block_number'] == 5
    assert before_period['first_diverged']['tracked_balance'] == '6'
    assert before_period['first_diverged']['onchain_balance'] == '7'
    assert before_period['first_diverged']['difference'] == '1'
    block_mock.assert_called_once_with(ts=Timestamp(START_TS + 5))
    assert query_mock.call_count == 1

    # A divergence occurring after the last tracked event is caught when to_timestamp is set.
    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'get_blocknumber_by_time', return_value=100) as end_block_mock,
        patch.object(
            node_inquirer,
            'query_archive_balance',
            side_effect=lambda *, block_number, **_: {
                100: FVal(10),
                1: FVal(1),
                4: FVal(5),
                6: FVal(7),
                7: FVal(8),
            }[block_number],
        ),
    ):
        after_last = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
                'to_timestamp': START_TS + 100,
            },
        ))
    assert after_last['status'] == 'diverged'
    assert after_last['total_events'] == 7
    assert after_last['last_matching']['block_number'] == 7
    assert after_last['first_diverged']['event_identifier'] is None
    assert after_last['first_diverged']['block_number'] == 100
    assert after_last['first_diverged']['timestamp'] == START_TS + 100
    assert after_last['first_diverged']['tracked_balance'] == '8'
    assert after_last['first_diverged']['onchain_balance'] == '10'
    assert after_last['first_diverged']['difference'] == '2'
    end_block_mock.assert_called_once_with(ts=Timestamp(START_TS + 100))

    # Invalid range is rejected by schema validation.
    assert_error_response(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': A_ETH.identifier,
                'from_timestamp': START_TS + 5,
                'to_timestamp': START_TS + 4,
            },
        ),
        contained_in_msg='from_timestamp must not be after to_timestamp',
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_find_onchain_erc1155_balance_divergence(rotkehlchen_api_server: APIServer) -> None:
    """The divergence search compares the balance of the token id for ERC1155 tokens"""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db, user_address = rotki.data.db, make_evm_address()
    token = get_or_create_evm_token(
        userdb=db,
        evm_address=(contract := make_evm_address()),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC1155,
        collectible_id='7',
        decimals=0,
    )
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(write_cursor, history=[EvmEvent(
            tx_ref=make_evm_tx_hash(),
            sequence_index=0,
            timestamp=TimestampMS((START_TS + idx) * 1000),
            location=LOCATION_ETHEREUM,
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            asset=token,
            amount=FVal(amount),
            location_label=user_address,
        ) for idx, amount in enumerate((5, 3))])

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    node_inquirer = rotki.chains_aggregator.ethereum.node_inquirer
    with (
        patch.object(node_inquirer, 'has_archive_node', return_value=True),
        patch.object(node_inquirer, 'get_archive_call_order', return_value=[object()]),
        patch.object(node_inquirer, 'get_blocknumber_by_time', side_effect=lambda ts, **_: ts - START_TS + 1),  # noqa: E501
        patch.object(
            node_inquirer,
            'call_contract',
            side_effect=lambda **kwargs: {1: 5, 2: 6}[kwargs['block_identifier']],
        ) as call_mock,
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={
                'evm_chain': 'ethereum',
                'address': user_address,
                'asset': token.identifier,
            },
        ))

    assert result['status'] == 'diverged'
    assert result['last_matching']['tracked_balance'] == '5'
    assert result['first_diverged']['tracked_balance'] == '8'
    assert result['first_diverged']['onchain_balance'] == '6'
    assert {
        (x.kwargs['contract_address'], tuple(x.kwargs['arguments']))
        for x in call_mock.call_args_list
    } == {(contract, (user_address, 7))}


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_asset_amounts_over_time(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[*create_swap_events(
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(asset=A_EUR, amount=FVal('24000.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('1.5')),
                group_identifier='trade1',
            ), *create_swap_events(  # Second swap with same asset and timestamp (multiple fill events of the same order)  # noqa: E501
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(asset=A_EUR, amount=FVal('8000.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('0.5')),
                group_identifier='trade2',
            )],
        )

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalassetamountsresource'),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS * 10,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    day_3_ts = START_TS + DAY_IN_SECONDS * 2
    assert result == {
        'times': [START_TS, day_3_ts, day_3_ts + 1, START_TS + DAY_IN_SECONDS * 3],
        'values': ['2', '1.5', '1.5', '3.5'],
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_asset_amounts_over_time_event_metrics(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[*create_swap_events(
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(asset=A_EUR, amount=FVal('24000.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('1.5')),
                group_identifier='trade1',
            ), *create_swap_events(  # Second swap with same asset and timestamp (multiple fill events of the same order)  # noqa: E501
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
                location=LOCATION_EXTERNAL,
                spend=AssetAmount(asset=A_EUR, amount=FVal('8000.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('0.5')),
                group_identifier='trade2',
            )],
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    processing_required, balances = HistoricalBalancesManager(db).get_assets_amounts_event_metrics(
        assets=(A_BTC,),
        from_ts=START_TS,
        to_ts=Timestamp(START_TS + DAY_IN_SECONDS * 10),
    )
    day_3_ts = START_TS + DAY_IN_SECONDS * 2
    assert processing_required is False
    assert balances == {
        START_TS: FVal('2'),
        day_3_ts: FVal('2.5'),
        day_3_ts + 1: FVal('1.5'),
        START_TS + DAY_IN_SECONDS * 3: FVal('3.5'),
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_asset_amounts_over_time_with_negative_amount(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    """The graph stops at the first negative balance and identifies the offending event."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    db.msg_aggregator.rotki_notifier = MockRotkiNotifier()  # type: ignore[assignment]
    events = [
        HistoryEvent(
            group_identifier='btc_spend_2',
            sequence_index=3,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('1.6'),  # spending more than remaining balance
            notes='BTC first overspend attempt',
        ),
        HistoryEvent(
            group_identifier='btc_spend_3',
            sequence_index=4,
            timestamp=ts_sec_to_ms(four_days_after_start := Timestamp(START_TS + DAY_IN_SECONDS * 4)),  # noqa: E501
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('0.7'),
            notes='BTC second overspend attempt',
        ),
    ]
    with db.user_write() as write_cursor:
        db_events = DBHistoryEvents(database=db)
        first_negative_event_id = db_events.add_history_event(
            write_cursor=write_cursor,
            event=events[0],
        )
        db_events.add_history_event(write_cursor=write_cursor, event=events[1])

    # Process events so event_metrics has the data (including negative balance detection)
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    # Verify negative balance was detected via WS message
    messages = db.msg_aggregator.rotki_notifier.messages  # type: ignore[union-attr]
    assert any(m.message_type == WSMessageType.NEGATIVE_BALANCE_DETECTED for m in messages)

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetamountsresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': four_days_after_start,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    day_3_ts = START_TS + DAY_IN_SECONDS * 2
    assert result == {
        'times': [START_TS, day_3_ts, day_3_ts + 1],
        'values': ['2', '1.5', '1.5'],
        'last_group_identifier': [first_negative_event_id, events[0].group_identifier],
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_asset_amounts_over_time_with_negative_amount_event_metrics(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    # Add more events to create a scenario with multiple potential negative balance events
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    db.msg_aggregator.rotki_notifier = MockRotkiNotifier()  # type: ignore[assignment]
    events = [
        HistoryEvent(
            group_identifier='btc_spend_2',
            sequence_index=3,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('1.6'),  # spending more than remaining balance
            notes='BTC first overspend attempt',
        ),
        HistoryEvent(
            group_identifier='btc_spend_3',
            sequence_index=4,
            timestamp=ts_sec_to_ms(four_days_after_start := Timestamp(START_TS + DAY_IN_SECONDS * 4)),  # noqa: E501
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('0.7'),
            notes='BTC second overspend attempt',
        ),
    ]
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=events,
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    # Check that negative balance was detected via WS message
    messages = db.msg_aggregator.rotki_notifier.messages  # type: ignore[union-attr]
    assert any(m.message_type == WSMessageType.NEGATIVE_BALANCE_DETECTED for m in messages)

    processing_required, balances = HistoricalBalancesManager(db).get_assets_amounts_event_metrics(
        assets=(A_BTC,),
        from_ts=START_TS,
        to_ts=four_days_after_start,
    )
    assert processing_required is False
    day_3_ts = START_TS + DAY_IN_SECONDS * 2
    assert balances == {
        START_TS: FVal('2'),
        day_3_ts: FVal('2.5'),
        day_3_ts + 1: FVal('1.5'),
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_assets_in_collection_amounts_over_time(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    db.msg_aggregator.rotki_notifier = MockRotkiNotifier()  # type: ignore[assignment]
    events = [
        HistoryEvent(
            group_identifier='btc_spend_2',
            sequence_index=3,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=Asset('eip155:1/erc20:0x2260FAC5E5542a773Aa44fBCfeDf7C193bc2C599'),  # WBTC
            amount=FVal('1.6'),  # spending more than remaining balance
            notes='BTC first overspend attempt',
        ),
        HistoryEvent(
            group_identifier='btc_spend_3',
            sequence_index=4,
            timestamp=ts_sec_to_ms(four_days_after_start := Timestamp(START_TS + DAY_IN_SECONDS * 4)),  # noqa: E501
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=Asset('eip155:100/erc20:0x8e5bBbb09Ed1ebdE8674Cda39A0c169401db4252'),  # WBTC
            amount=FVal('0.7'),
            notes='BTC second overspend attempt',
        ),
    ]
    with db.user_write() as write_cursor:
        db_events = DBHistoryEvents(database=db)
        first_negative_event_id = db_events.add_history_event(
            write_cursor=write_cursor,
            event=events[0],
        )
        db_events.add_history_event(write_cursor=write_cursor, event=events[1])

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    # Check that negative balance was detected via WS message
    messages = db.msg_aggregator.rotki_notifier.messages  # type: ignore[union-attr]
    assert any(m.message_type == WSMessageType.NEGATIVE_BALANCE_DETECTED for m in messages)

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetamountsresource',
        ),
        json={
            'collection_id': 40,
            'from_timestamp': START_TS,
            'to_timestamp': four_days_after_start,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    day_3_ts = START_TS + DAY_IN_SECONDS * 2
    assert result == {
        'times': [START_TS, day_3_ts, day_3_ts + 1],
        'values': ['2', '1.5', '1.5'],
        'last_group_identifier': [first_negative_event_id, events[0].group_identifier],
    }

    processing_required, balances = HistoricalBalancesManager(db).get_assets_amounts_event_metrics(
        assets=(A_BTC, events[0].asset, events[1].asset),
        from_ts=START_TS,
        to_ts=four_days_after_start,
    )
    assert processing_required is False
    assert balances == {
        START_TS: FVal('2'),
        day_3_ts: FVal('2.5'),
        day_3_ts + 1: FVal('1.5'),
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_balance_before_first_event(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    """Test getting historical balances before any events returns processing_required=False
    since no events exist before the requested timestamp."""
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={'timestamp': START_TS - DAY_IN_SECONDS},  # Day before first event
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['processing_required'] is False
    assert 'entries' not in result


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_balance_unknown_asset(rotkehlchen_api_server: APIServer) -> None:
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={
            'asset': 'UNKNOWN',
            'timestamp': START_TS,
        },
    )

    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset UNKNOWN',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('have_decoders', [True])
def test_get_historical_asset_balance_without_premium(rotkehlchen_api_server: APIServer) -> None:
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'timestamphistoricalbalanceresource',
        ),
        json={
            'asset': 'BTC',
            'timestamp': START_TS,
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='does not have a premium subscription',
        status_code=HTTPStatus.FORBIDDEN,
    )


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_historical_balances_after_event_edit(rotkehlchen_api_server: APIServer) -> None:
    """Moving a processed receipt leaves an empty day and an old amount until replay."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    history = DBHistoryEvents(db)
    event = HistoryEvent(
        group_identifier='moved_receipt',
        sequence_index=0,
        timestamp=ts_sec_to_ms(DAY_AFTER_START_TS),
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        location=LOCATION_BLOCKCHAIN,
        asset=A_ETH,
        amount=FVal(10),
    )
    with db.user_write() as cursor:
        event.identifier = history.add_history_event(write_cursor=cursor, event=event)
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    event.timestamp = ts_sec_to_ms(START_TS)
    event.amount = FVal(15)
    with db.user_write() as cursor:
        history.edit_history_event(
            write_cursor=cursor,
            event=event,
            mapping_state=HistoryMappingState.CUSTOMIZED,
        )

    url = api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource')
    assert_error_response(
        response=requests.post(url, json={'timestamp': START_TS - 1, 'group_by_account': True}),
        contained_in_msg='No historical data found',
        status_code=HTTPStatus.NOT_FOUND,
    )
    assert assert_proper_sync_response_with_result(requests.post(
        url, json={'timestamp': START_TS, 'group_by_account': True},
    )) == {'processing_required': False, 'stale': True}
    result = assert_proper_sync_response_with_result(requests.post(
        url, json={'timestamp': DAY_AFTER_START_TS, 'group_by_account': True},
    ))
    assert result['stale'] is True
    assert result['entries'][0]['amount'] == '10'

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    for timestamp in (START_TS, DAY_AFTER_START_TS):
        result = assert_proper_sync_response_with_result(requests.post(
            url, json={'timestamp': timestamp, 'group_by_account': True},
        ))
        assert result['stale'] is False
        assert result['entries'][0]['amount'] == '15'


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_historical_balances_snapshot_consistent_during_concurrent_delete(
        rotkehlchen_api_server: APIServer,
) -> None:
    """A delete landing between reading the stale marker and balances cannot produce a torn 404."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    assert db.conn._read_pool is not None
    history = DBHistoryEvents(db)
    event = HistoryEvent(
        group_identifier='deleted_receipt',
        sequence_index=0,
        timestamp=ts_sec_to_ms(START_TS),
        event_type=HistoryEventType.RECEIVE,
        event_subtype=HistoryEventSubType.NONE,
        location=LOCATION_BLOCKCHAIN,
        asset=A_ETH,
        amount=FVal(10),
    )
    with db.user_write() as cursor:
        event_id = history.add_history_event(write_cursor=cursor, event=event)
    assert event_id is not None
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    original_get_balances = HistoricalBalancesManager.get_balances
    writer_error: list[BaseException] = []
    deleted = False

    def delete_event_on_writer_thread() -> None:
        try:
            history.delete_history_events_by_identifier(identifiers=[event_id])
        except BaseException as exc:  # pragma: no cover - surfaced by assertion below
            writer_error.append(exc)

    def get_balances_with_concurrent_delete(
            self: HistoricalBalancesManager,
            *args: object,
            **kwargs: object,
    ) -> object:
        nonlocal deleted
        if not deleted:
            deleted = True
            writer = threading.Thread(target=delete_event_on_writer_thread)
            writer.start()
            writer.join(timeout=10)
            assert not writer.is_alive(), 'Concurrent delete writer thread deadlocked'
            assert len(writer_error) == 0, f'Concurrent delete failed: {writer_error[0]}'
        return original_get_balances(self, *args, **kwargs)  # type: ignore[arg-type]

    url = api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource')
    with patch.object(
        HistoricalBalancesManager,
        'get_balances',
        get_balances_with_concurrent_delete,
    ):
        in_flight = assert_proper_sync_response_with_result(requests.post(
            url, json={'timestamp': START_TS, 'group_by_account': True},
        ))
    assert deleted is True
    assert in_flight['stale'] is False
    assert in_flight['processing_required'] is False
    assert in_flight['entries'][0]['amount'] == '10'

    after_delete = assert_proper_sync_response_with_result(requests.post(
        url, json={'timestamp': START_TS, 'group_by_account': True},
    ))
    assert after_delete == {'processing_required': False, 'stale': True}


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_current_historical_balances_after_liquidation(rotkehlchen_api_server: APIServer) -> None:
    """A closed portfolio has a chart even when there are no positive holdings left."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    url = api_url_for(rotkehlchen_api_server, 'currenthistoricalbalanceresource')
    assert_error_response(
        response=requests.post(url, json={}),
        contained_in_msg='No historical data found',
        status_code=HTTPStatus.NOT_FOUND,
    )
    for ts, amount in ((START_TS, '2'), (DAY_AFTER_START_TS, '0')):
        add_balance_bucket(db, None, amount, ts)

    assert assert_proper_sync_response_with_result(requests.post(url, json={})) == {
        'entries': [], 'has_history': True, 'processing_required': False, 'stale': False,
    }
    assert_error_response(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource'),
            json={'timestamp': DAY_AFTER_START_TS, 'group_by_account': True},
        ),
        contained_in_msg='No historical data found',
        status_code=HTTPStatus.NOT_FOUND,
    )
    with db.user_write() as cursor:
        db.add_to_ignored_assets(cursor, A_ETH)
    assert_error_response(
        response=requests.post(url, json={}),
        contained_in_msg='No historical data found',
        status_code=HTTPStatus.NOT_FOUND,
    )


@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_current_historical_balances_stale_flag(
        rotkehlchen_api_server: APIServer,
) -> None:
    """The response reports whether processed balances are stale so the frontend can warn
    when recent event edits have not been folded into the derived balances yet.
    """
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='btc_receive_1',
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location=LOCATION_BLOCKCHAIN,
                asset=A_BTC,
                amount=FVal('2'),
                notes='Receive BTC',
            )],
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'currenthistoricalbalanceresource'),
        json={},
    ))
    assert result['processing_required'] is False
    assert result['stale'] is False
    assert result['entries'] == [{
        'location': LOCATION_BLOCKCHAIN,
        'location_label': None,
        'protocol': None,
        'asset': A_BTC.identifier,
        'amount': '2',
        'is_liability': False,
    }]

    # Editing an event marks the derived balances stale until processing runs again.
    with db.user_write() as write_cursor:
        db.set_static_cache(
            write_cursor=write_cursor,
            name=DBCacheStatic.STALE_BALANCES_FROM_TS,
            value=str(ts_sec_to_ms(START_TS)),
        )
    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'currenthistoricalbalanceresource'),
        json={},
    ))
    assert result['stale'] is True


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize(('protocol', 'symbol'), [
    ('aave-v2', 'variableDebtUSDC'),
    ('aave-v3', 'variableDebtEthUSDC'),
    ('spark', 'stableDebtUSDC.e'),
])
def test_current_historical_balances_marks_debt_tokens_as_liabilities(
        rotkehlchen_api_server: APIServer,
        protocol: str,
        symbol: str,
) -> None:
    """The debt token is the liability. The borrowed cash cannot create a second loan."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    user_address = make_evm_address()
    usdc_token = get_or_create_evm_token(
        userdb=db,
        evm_address=string_to_evm_address('0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'),
        chain_id=ChainID.ETHEREUM,
        name='USD Coin',
        symbol='USDC',
        decimals=6,
    )
    debt_token = get_or_create_evm_token(
        userdb=db,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        name='USDC debt',
        symbol=symbol,
        decimals=6,
        protocol=protocol,
    )
    unknown_asset = Asset('UNKNOWN_REMOVED_TOKEN')
    with db.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO assets(identifier) VALUES (?)',
            (unknown_asset.identifier,),
        )
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=ts_sec_to_ms(START_TS),
                    location=LOCATION_ETHEREUM,
                    location_label=user_address,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.NONE,
                    asset=A_ETH,
                    amount=FVal('2'),
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=ts_sec_to_ms(Timestamp(START_TS + 5)),
                    location=LOCATION_ETHEREUM,
                    location_label=user_address,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.GENERATE_DEBT,
                    counterparty=protocol,
                    asset=usdc_token,
                    amount=FVal('500'),
                ),
                EvmEvent(
                    tx_ref=make_evm_tx_hash(),
                    sequence_index=0,
                    timestamp=ts_sec_to_ms(Timestamp(START_TS + 10)),
                    location=LOCATION_ETHEREUM,
                    location_label=user_address,
                    event_type=HistoryEventType.RECEIVE,
                    event_subtype=HistoryEventSubType.RECEIVE_WRAPPED,
                    counterparty=protocol,
                    asset=debt_token,
                    amount=FVal('1000'),
                ),
            ],
        )
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)
    add_balance_bucket(
        database=db,
        address=user_address,
        amount='3',
        ts=Timestamp(START_TS + 15),
        asset=unknown_asset,
        apply_stale_marker=False,
    )

    result = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'currenthistoricalbalanceresource'),
        json={},
    ))
    by_asset = {entry['asset']: entry for entry in result['entries']}
    assert by_asset[A_ETH.identifier]['is_liability'] is False
    assert by_asset[usdc_token.identifier]['is_liability'] is False
    assert by_asset[debt_token.identifier]['is_liability'] is True
    assert by_asset[debt_token.identifier]['amount'] == '1000'
    assert by_asset[unknown_asset.identifier]['is_liability'] is False
    assert by_asset[unknown_asset.identifier]['amount'] == '3'

    netvalue = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
        json={'changes_only': True},
    ))
    assert 'debts' not in netvalue
    assert netvalue['liability_assets'] == [debt_token.identifier]
    assert netvalue['values'] == [{key: entry['amount'] for key, entry in by_asset.items()}]


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_netvalue(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=[HistoryEvent(
                group_identifier='eur_receive_1',
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.NONE,
                location=LOCATION_BLOCKCHAIN,
                asset=A_EUR,
                amount=FVal('20000'),
                notes='Receive EUR',
            ), *create_swap_events(
                timestamp=ts_sec_to_ms(DAY_AFTER_START_TS),
                location=LOCATION_BLOCKCHAIN,
                group_identifier='1xyz',
                spend=AssetAmount(asset=A_EUR, amount=FVal('3200.0')),
                receive=AssetAmount(asset=A_BTC, amount=FVal('0.2')),
            ), *create_swap_events(
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 2)),
                location=LOCATION_BLOCKCHAIN,
                group_identifier='2xyz',
                spend=AssetAmount(asset=A_ETH, amount=FVal('0.2')),
                receive=AssetAmount(asset=A_EUR, amount=FVal('240.0')),
            )],
        )

    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
        json={'from_timestamp': START_TS, 'to_timestamp': START_TS + DAY_IN_SECONDS * 3},
    )
    result = assert_proper_sync_response_with_result(response)

    assert result['processing_required'] is False
    assert len(result['times']) == len(result['values']) == 3

    expected_timestamps = [
        timestamp_to_daystart_timestamp(START_TS),  # Day 1
        timestamp_to_daystart_timestamp(DAY_AFTER_START_TS),  # Day 2
        timestamp_to_daystart_timestamp(Timestamp(START_TS + DAY_IN_SECONDS * 2)),  # Day 3
    ]
    expected_balances = [
        {  # Day 1: Initial balances (2 BTC, 10 ETH from fixture) + 20000 EUR receive
            A_BTC.identifier: '2',
            A_ETH.identifier: '10',
            A_EUR.identifier: '20000',
        },
        {  # Day 2: After EUR -> BTC swap (+0.2 BTC, -3200 EUR)
            A_BTC.identifier: '2.2',
            A_ETH.identifier: '10',
            A_EUR.identifier: '16800',
        },
        {  # Day 3: After BTC spend (-0.5) and ETH -> EUR swap (-0.2 ETH, +240 EUR)
            A_BTC.identifier: '1.7',
            A_ETH.identifier: '10.5',
            A_EUR.identifier: '17040',
        },
    ]

    for timestamp, balances, expected_ts, expected_bal in zip(
        result['times'],
        result['values'],
        expected_timestamps,
        expected_balances,
        strict=True,
    ):
        assert timestamp == expected_ts
        assert balances == expected_bal

    sparse = assert_proper_sync_response_with_result(requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
        json={'from_timestamp': START_TS, 'changes_only': True},
    ))
    assert sparse == {
        'liability_assets': [],
        'processing_required': False,
        'processing_stops': 1,  # The ETH swap spends from a different location than the receive.
        'stale': False,
        'times': expected_timestamps,
        'values': [
            expected_balances[0], {'BTC': '2.2', 'EUR': '16800'}, expected_balances[2],
        ],
    }

    # now, ignore an asset and see the result is expected.
    with db.user_write() as write_cursor:
        db.add_to_ignored_assets(write_cursor=write_cursor, asset=A_BTC)

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
        json={'from_timestamp': START_TS},
    )
    result = assert_proper_sync_response_with_result(response)

    assert result['processing_required'] is False
    assert len(result['times']) == len(result['values']) == 3

    expected_balances_ignored = [
        {A_ETH.identifier: '10', A_EUR.identifier: '20000'},
        {A_ETH.identifier: '10', A_EUR.identifier: '16800'},
        {A_ETH.identifier: '10.5', A_EUR.identifier: '17040'},
    ]

    for timestamp, balances, expected_ts, expected_bal in zip(
        result['times'],
        result['values'],
        expected_timestamps,
        expected_balances_ignored,
        strict=True,
    ):
        assert timestamp == expected_ts
        assert balances == expected_bal


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_netvalue_changes_visibility(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Keep liquidity positions while hiding spam, collectibles and their processing stops."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    address = make_evm_address()
    position = 'eip155:1/erc721:0xbD216513d74C8cf14cf4747E6AaA6420FF64ee9e/7'
    collectible = 'solana/nft:collectible'
    with db.user_write() as cursor:
        db.add_asset_identifiers(cursor, [position, collectible])
    with globaldb.conn.write_ctx() as cursor:
        cursor.execute(
            'UPDATE evm_tokens SET protocol=? WHERE identifier=?',
            (SPAM_PROTOCOL, A_USDC.identifier),
        )
    for asset in (A_USDC, Asset(collectible), Asset(position)):
        event_id = add_balance_bucket(db, address, '1', START_TS, asset=asset)
        if asset.identifier != position:
            with db.user_write() as cursor:
                cursor.execute(
                    'INSERT INTO bucket_processing_stops(location, location_label, asset, '
                    'event_identifier, event_timestamp, derived_balance_before_event, '
                    'negative_amount) VALUES(?, ?, ?, ?, ?, 1, -1)',
                    (
                        LOCATION_ETHEREUM, address, asset.identifier, event_id,
                        ts_sec_to_ms(START_TS),
                    ),
                )
    url = api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource')
    full = assert_proper_sync_response_with_result(requests.post(url, json={}))
    assert full['values'] == [{position: '1', collectible: '1', A_USDC.identifier: '1'}]
    assert full['processing_stops'] == 2
    changes = assert_proper_sync_response_with_result(requests.post(
        url, json={'changes_only': True},
    ))
    assert changes['values'] == [{position: '1'}]
    assert changes['processing_stops'] == 0


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_netvalue_processing_status(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    url = api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource')
    with db.user_write() as cursor:
        db.set_static_cache(
            cursor, DBCacheStatic.STALE_BALANCES_FROM_TS, str(ts_sec_to_ms(START_TS) + 999),
        )
    before = assert_proper_sync_response_with_result(requests.post(
        url, json={'changes_only': True, 'to_timestamp': START_TS - 1},
    ))
    assert before == {
        'liability_assets': [],
        'processing_required': False,
        'processing_stops': 0,
        'stale': False,
    }
    with db.user_write() as cursor:
        db.set_static_cache(cursor, DBCacheStatic.INCOMPLETE_BALANCE_METRICS, '1')
    partial = assert_proper_sync_response_with_result(requests.post(
        url, json={'changes_only': True, 'to_timestamp': START_TS},
    ))
    assert partial == {
        'liability_assets': [],
        'processing_required': True,
        'processing_stops': 0,
        'stale': True,
        'times': [START_TS],
        'values': [{'BTC': '2'}],
    }


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_netvalue_with_negative_balance_events(
        rotkehlchen_api_server: APIServer,
        setup_historical_data: None,
) -> None:
    """Test that get_historical_netvalue handles negative balance scenarios properly."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    db.msg_aggregator.rotki_notifier = MockRotkiNotifier()  # type: ignore[assignment]

    # Add events that would create negative balance
    events = [
        HistoryEvent(
            group_identifier='btc_spend_2',
            sequence_index=3,
            timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS * 3)),
            event_type=HistoryEventType.SPEND,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('1.6'),  # spending more than remaining balance (1.5)
            notes='BTC overspend',
        ),
    ]
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=events,
        )

    time.sleep(0.1)  # allow db write to complete before processing
    process_historical_balances(database=db, msg_aggregator=db.msg_aggregator)

    # Verify negative balance was detected via WS message
    messages = db.msg_aggregator.rotki_notifier.messages  # type: ignore[union-attr]
    assert any(m.message_type == WSMessageType.NEGATIVE_BALANCE_DETECTED for m in messages)

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
        json={'from_timestamp': START_TS, 'to_timestamp': START_TS + DAY_IN_SECONDS * 4},
    )
    result = assert_proper_sync_response_with_result(response)

    # All events evaluated (including negative balance skips) so processing_required is False
    assert result['processing_required'] is False
    assert result['processing_stops'] == 1
    assert result['stale'] is False
    url = api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource')
    before_stop = assert_proper_sync_response_with_result(requests.post(
        url, json={'changes_only': True, 'to_timestamp': START_TS + DAY_IN_SECONDS * 3 - 1},
    ))
    assert before_stop['processing_stops'] == 0
    with db.user_write() as cursor:
        db.add_to_ignored_assets(write_cursor=cursor, asset=A_BTC)
    ignored = assert_proper_sync_response_with_result(requests.post(
        url, json={'changes_only': True, 'from_timestamp': START_TS + DAY_IN_SECONDS * 4},
    ))
    assert ignored['processing_stops'] == 0
    assert ignored['values'] == [{'ETH': '10.5'}]
    expected_timestamps = [
        timestamp_to_daystart_timestamp(START_TS),  # Day 1
        timestamp_to_daystart_timestamp(Timestamp(START_TS + DAY_IN_SECONDS * 2)),  # Day 3
    ]
    expected_balances = [
        {A_BTC.identifier: '2', A_ETH.identifier: '10'},  # Day 1: Initial receives from fixture
        {A_BTC.identifier: '1.5', A_ETH.identifier: '10.5'},  # Day 3: After partial BTC spend and ETH deposit into account  # noqa: E501
    ]

    assert len(result['times']) == len(expected_timestamps)
    assert len(result['values']) == len(expected_balances)
    for timestamp, balances, expected_ts, expected_bal in zip(
        result['times'],
        result['values'],
        expected_timestamps,
        expected_balances,
        strict=True,
    ):
        assert timestamp == expected_ts
        assert balances == expected_bal


@pytest.mark.vcr(filter_query_parameters=['apikey', 'api_key'])
@pytest.mark.freeze_time('2025-03-06 00:00:00 GMT')
@pytest.mark.parametrize('should_mock_price_queries', [False])
@pytest.mark.skip(reason='cassette contains a removed CryptoCompare API key')
def test_get_historical_prices_per_asset(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + 2 * DAY_IN_SECONDS,
            'interval': DAY_IN_SECONDS,
            'async_query': True,
        },
    )
    task_id = assert_ok_async_response(response)
    outcome = wait_for_async_task(rotkehlchen_api_server, task_id)
    assert outcome['result']['no_prices_timestamps'] == []
    assert outcome['result']['prices'] == {
        '1672531200': '15519.8178641018',
        '1672617600': '15615.0005870507',
        '1672704000': '15806.226022787',
    }

    # invalid asset
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'INVALID',
            'from_timestamp': START_TS,
            'to_timestamp': DAY_AFTER_START_TS,
            'interval': DAY_IN_SECONDS,
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='Unknown asset INVALID',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # Test timestamps not aligned with interval - API should auto-adjust them
    two_day_interval = DAY_IN_SECONDS * 2
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'ETH',
            'from_timestamp': START_TS + 5000,  # Not interval-aligned
            'to_timestamp': START_TS + 3 * DAY_IN_SECONDS - 1000,  # Also not aligned
            'interval': two_day_interval,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert str(START_TS) in result['prices']
    assert str(START_TS + 2 * two_day_interval) in result['prices']

    # asset with no historical prices
    get_or_create_evm_token(
        userdb=rotkehlchen_api_server.rest_api.rotkehlchen.data.db,
        evm_address=string_to_evm_address('0x5875eEE11Cf8398102FdAd704C9E96607675467a'),
        chain_id=ChainID.BASE,
        decimals=18,
        symbol='sUSDS',
    )
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'eip155:8453/erc20:0x5875eEE11Cf8398102FdAd704C9E96607675467a',
            'from_timestamp': START_TS,
            'to_timestamp': DAY_AFTER_START_TS,
            'interval': DAY_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['prices'] == {}
    assert result['no_prices_timestamps'] == [START_TS, DAY_AFTER_START_TS]

    # invalid from_timestamp > to_timestamp
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': DAY_AFTER_START_TS,
            'to_timestamp': START_TS,
            'interval': DAY_IN_SECONDS,
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='from_timestamp must be smaller than to_timestamp',
        status_code=HTTPStatus.BAD_REQUEST,
    )

    # test only cached prices
    globaldb.add_historical_prices([HistoricalPrice(
        from_asset=A_DASH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=START_TS,
        price=Price(FVal('10')),
    ), HistoricalPrice(
        from_asset=A_DASH,
        to_asset=A_EUR,
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
        timestamp=DAY_AFTER_START_TS,
        price=Price(FVal('20')),
    )])
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'DASH',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + (DAY_IN_SECONDS * 10),
            'interval': DAY_IN_SECONDS,
            'only_cache_period': 3600,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['prices'] == {
        str(START_TS): '10',
        str(DAY_AFTER_START_TS): '20',
    }

    # test future timestamp exclusion
    current_time = ts_now()
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': current_time - DAY_IN_SECONDS,
            'to_timestamp': (future_ts := current_time + DAY_IN_SECONDS),  # Include timestamp in the future  # noqa: E501
            'interval': DAY_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert str(future_ts) not in result['prices']
    assert future_ts not in result['no_prices_timestamps']
    assert future_ts not in result['rate_limited_prices_timestamps']
    assert max(int(ts) for ts in result['prices']) <= current_time

    # test excluded timestamps
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + 2 * DAY_IN_SECONDS,
            'interval': DAY_IN_SECONDS,
            'exclude_timestamps': [DAY_AFTER_START_TS],  # Exclude middle timestamp
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert str(START_TS) in result['prices']
    assert str(DAY_AFTER_START_TS) not in result['prices']
    assert str(START_TS + 2 * DAY_IN_SECONDS) in result['prices']
    assert DAY_AFTER_START_TS not in result['no_prices_timestamps']

    # Test both rate limited and no price found scenarios
    original_query_historical_price = PriceHistorian.query_historical_price

    def mock_query_historical_price(from_asset, to_asset, timestamp):
        # Rate limit for one timestamp
        if timestamp == DAY_AFTER_START_TS:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=True,
            )
        # No price found for another timestamp
        elif timestamp == START_TS + 2 * DAY_IN_SECONDS:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                rate_limited=False,
            )
        # Normal behavior for other timestamps
        return original_query_historical_price(from_asset, to_asset, timestamp)

    with patch('rotkehlchen.history.price.PriceHistorian.query_historical_price', side_effect=mock_query_historical_price):  # noqa: E501
        response = requests.post(
            api_url_for(
                rotkehlchen_api_server,
                'historicalpricesperassetresource',
            ),
            json={
                'asset': 'BTC',
                'from_timestamp': START_TS,
                'to_timestamp': START_TS + 3 * DAY_IN_SECONDS,
                'interval': DAY_IN_SECONDS,
            },
        )
        result = assert_proper_sync_response_with_result(response)
        # The first timestamp should have a price
        assert str(START_TS) in result['prices']

        # The second timestamp should be rate limited
        assert str(DAY_AFTER_START_TS) not in result['prices']
        assert DAY_AFTER_START_TS not in result['no_prices_timestamps']
        assert DAY_AFTER_START_TS in result['rate_limited_prices_timestamps']

        # The third timestamp should have no price found (not rate limited)
        assert str(START_TS + 2 * DAY_IN_SECONDS) not in result['prices']
        assert START_TS + 2 * DAY_IN_SECONDS in result['no_prices_timestamps']
        assert START_TS + 2 * DAY_IN_SECONDS not in result['rate_limited_prices_timestamps']

        # The fourth timestamp should have a price (uses original function)
        assert str(START_TS + 3 * DAY_IN_SECONDS) in result['prices']


def test_historical_prices_per_asset_failure_kinds(rotkehlchen_api_server: APIServer) -> None:
    """A day the oracle could not be reached is reported apart from rate limits and real misses.

    A rate limit is also a remote error, so it has to stay rate limited rather than count as a
    failure, and only a day with neither flag means the oracles have no price for it.
    """
    rate_limited_ts = DAY_AFTER_START_TS
    no_price_ts = Timestamp(START_TS + 2 * DAY_IN_SECONDS)
    unreachable_ts = Timestamp(START_TS + 3 * DAY_IN_SECONDS)
    failures = {
        rate_limited_ts: {'rate_limited': True, 'remote_error': True},
        no_price_ts: {},
        unreachable_ts: {'remote_error': True},
    }

    def mock_query_historical_price(from_asset, to_asset, timestamp):
        if (flags := failures.get(timestamp)) is not None:
            raise NoPriceForGivenTimestamp(
                from_asset=from_asset,
                to_asset=to_asset,
                time=timestamp,
                **flags,
            )
        return Price(FVal('20000'))

    with patch('rotkehlchen.history.price.PriceHistorian.query_historical_price', side_effect=mock_query_historical_price):  # noqa: E501
        response = requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource'),
            json={
                'asset': 'BTC',
                'from_timestamp': START_TS,
                'to_timestamp': unreachable_ts,
                'interval': DAY_IN_SECONDS,
            },
        )

    result = assert_proper_sync_response_with_result(response)
    assert result['prices'] == {str(START_TS): '20000'}
    assert result['rate_limited_prices_timestamps'] == [rate_limited_ts]
    assert result['no_prices_timestamps'] == [no_price_ts]
    assert result['failed_prices_timestamps'] == [unreachable_ts]


def test_historical_price_cache_only_special_assets(
        rotkehlchen_api_server: APIServer,
        globaldb: GlobalDBHandler,
) -> None:
    """Test special assets work with only_cache_period."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    # Test EURe collection asset cache consistency
    response_no_cache = requests.post(  # Query without cache
        api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource'),
        json={
            'asset': (eure_asset := 'eip155:100/erc20:0xcB444e90D8198415266c6a2724b7900fb12FC56E'),
            'interval': DAY_IN_SECONDS,
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
        },
    )
    result_no_cache = assert_proper_sync_response_with_result(response_no_cache)
    response_cache_only = requests.post(  # query with cache only
        api_url_for(rotkehlchen_api_server, 'historicalpricesperassetresource'),
        json={
            'asset': eure_asset,
            'interval': DAY_IN_SECONDS,
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
            'only_cache_period': HOUR_IN_SECONDS,
        },
    )
    result_cache_only = assert_proper_sync_response_with_result(response_cache_only)
    assert result_no_cache['prices'] == result_cache_only['prices']

    with db.conn.write_ctx() as write_cursor:
        db.set_setting(write_cursor=write_cursor, name='main_currency', value=A_USD)

    # KFEE should return fixed $0.01 price
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'KFEE',
            'from_timestamp': (kfee_ts := START_TS + DAY_IN_SECONDS),
            'to_timestamp': kfee_ts + 10,
            'interval': 5,
            'only_cache_period': HOUR_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert str(kfee_ts) in result['prices']
    assert result['prices'][str(kfee_ts)] == '0.01'
    # a cache-only read never reaches an oracle, so nothing can fail to reach one
    assert result['failed_prices_timestamps'] == []

    # Test that ETH2 should use ETH price
    globaldb.add_historical_prices(entries=[HistoricalPrice(
        from_asset=A_ETH,
        to_asset=A_USD,
        timestamp=START_TS,
        price=Price(FVal('1400')),
        source=HistoricalPriceOracle.CRYPTOCOMPARE,
    )])
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalpricesperassetresource',
        ),
        json={
            'asset': 'ETH2',
            'interval': DAY_IN_SECONDS,
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
            'only_cache_period': HOUR_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert str(START_TS) in result['prices']
    assert result['prices'][str(START_TS)] == '1400'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('default_mock_price_value', [ONE])  # for the cost basis pass
def test_get_historical_asset_amounts_processing_required(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Processing updates event metrics while the graph remains available on demand."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    balances_manager = HistoricalBalancesManager(db)
    assert balances_manager.get_assets_amounts_event_metrics(
        assets=(A_BTC,),
        from_ts=START_TS,
        to_ts=Timestamp(START_TS + DAY_IN_SECONDS),
    ) == (False, None)
    events = [
        HistoryEvent(
            group_identifier='btc_receive_1',
            sequence_index=0,
            timestamp=ts_sec_to_ms(START_TS),
            event_type=HistoryEventType.RECEIVE,
            event_subtype=HistoryEventSubType.NONE,
            location=LOCATION_BLOCKCHAIN,
            asset=A_BTC,
            amount=FVal('2'),
            notes='Receive BTC',
        ),
    ]
    with db.user_write() as write_cursor:
        DBHistoryEvents(database=db).add_history_events(
            write_cursor=write_cursor,
            history=events,
        )

    assert balances_manager.get_assets_amounts_event_metrics(
        assets=(A_BTC,),
        from_ts=START_TS,
        to_ts=Timestamp(START_TS + DAY_IN_SECONDS),
    ) == (True, None)

    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetamountsresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result == {'times': [START_TS], 'values': ['2']}

    response = requests.post(
        api_url_for(rotkehlchen_api_server, 'timestamphistoricalbalanceresource'),
        json={'timestamp': START_TS, 'group_by_account': True},
    )
    result = assert_proper_sync_response_with_result(response)
    assert result['processing_required'] is True
    assert 'entries' not in result

    # trigger processing via the API
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'triggertaskresource',
        ),
        json={'async_query': False, 'task': TaskName.HISTORICAL_BALANCE_PROCESSING.serialize()},
    )
    assert assert_proper_sync_response_with_result(response) is True

    # The trigger acknowledges scheduling, not completion of the background processing.
    supervisor = rotkehlchen_api_server.rest_api.rotkehlchen.task_supervisor
    with supervisor.lock:
        processing_tasks = [
            task for task in supervisor.tasks
            if task.task_name == HISTORICAL_BALANCE_PROCESSING_TASK_NAME
        ]
    for task in processing_tasks:
        task.join(timeout=30)
        assert task.dead, 'Historical balance processing did not finish'
        task.get()  # Propagate processing failures before checking the resulting balances.

    # now data should be available
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetamountsresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
        },
    )
    result = assert_proper_sync_response_with_result(response)
    assert result == {'times': [START_TS], 'values': ['2']}
    assert balances_manager.get_assets_amounts_event_metrics(
        assets=(A_BTC,),
        from_ts=START_TS,
        to_ts=Timestamp(START_TS + DAY_IN_SECONDS),
    ) == (False, {START_TS: FVal('2')})


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_get_historical_asset_amounts_no_events(
        rotkehlchen_api_server: APIServer,
) -> None:
    """The graph returns 404 when no events exist."""
    response = requests.post(
        api_url_for(
            rotkehlchen_api_server,
            'historicalassetamountsresource',
        ),
        json={
            'asset': 'BTC',
            'from_timestamp': START_TS,
            'to_timestamp': START_TS + DAY_IN_SECONDS,
        },
    )
    assert_error_response(
        response=response,
        contained_in_msg='No historical data found',
        status_code=HTTPStatus.NOT_FOUND,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
def test_divergence_rejects_erc721(rotkehlchen_api_server: APIServer) -> None:
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    nft = get_or_create_evm_token(
        userdb=db, evm_address=make_evm_address(), chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC721, collectible_id='182', decimals=0,
    )
    assert_error_response(
        response=requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainhistoricalbalancedivergenceresource'),
            json={'evm_chain': 'ethereum', 'address': make_evm_address(), 'asset': nft.identifier},
        ),
        contained_in_msg='ERC721 balanceOf counts the collection',
        status_code=HTTPStatus.BAD_REQUEST,
    )


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_compare_onchain_balance_changes(rotkehlchen_api_server: APIServer) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    node = rotki.chains_aggregator.ethereum.node_inquirer
    address = make_evm_address()
    url = api_url_for(rotkehlchen_api_server, 'onchainbalancechangesresource')
    payload = {'evm_chain': 'ethereum', 'address': address, 'asset': 'ETH', 'block_number': 42}
    invalid = requests.post(url, json=payload | {'block_number': 0})
    assert invalid.status_code == HTTPStatus.BAD_REQUEST
    with patch.object(node, 'has_archive_node', return_value=False):
        response = requests.post(url, json=payload)
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json()['result']['code'] == 'archive_node_required'

    hashes = [make_evm_tx_hash() for _ in range(3)]
    with db.user_write() as cursor:
        DBEvmTx(db).add_transactions(
            write_cursor=cursor,
            evm_transactions=[
                EvmTransaction(
                    tx_hash=tx_hash,
                    chain_id=ChainID.ETHEREUM,
                    timestamp=Timestamp(START_TS + idx),
                    block_number=42 if idx < 2 else 43,
                    from_address=address,
                    to_address=make_evm_address(),
                    value=0,
                    gas=21000,
                    gas_price=1,
                    gas_used=21000,
                    input_data=b'',
                    nonce=idx,
                )
                for idx, tx_hash in enumerate(hashes)
            ],
            relevant_address=None,
        )
        DBHistoryEvents(db).add_history_events(
            write_cursor=cursor,
            history=[
                EvmEvent(
                    tx_ref=hashes[idx],
                    sequence_index=sequence,
                    timestamp=TimestampMS((START_TS + idx) * 1000),
                    location=LOCATION_ETHEREUM,
                    event_type=event_type,
                    event_subtype=(
                        HistoryEventSubType.FEE if sequence else HistoryEventSubType.NONE
                    ),
                    counterparty=CPT_GAS if sequence else None,
                    asset=A_ETH,
                    amount=FVal(amount),
                    location_label=address,
                )
                for idx, sequence, event_type, amount in (
                    (0, 0, HistoryEventType.SPEND, '0.02'),
                    (0, 1, HistoryEventType.SPEND, '0.001'),
                    (1, 0, HistoryEventType.RECEIVE, '0.01'),
                    (2, 0, HistoryEventType.RECEIVE, '1'),
                )
            ],
        )

        # Ignoring a group for PnL does not remove its wallet movement from checkpoints.
        db.add_to_ignored_action_ids(write_cursor=cursor, identifiers=[f'1{hashes[1]}'])
        for asset in (A_ETH, A_USDC):
            for block in (41, 42):
                db.set_historical_balance_cache(
                    write_cursor=cursor, blockchain=SupportedBlockchain.ETHEREUM,
                    address=address, asset=asset, amount=ONE, timestamp=Timestamp(START_TS),
                    block_number=block,
                )

    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(node, 'get_block_timestamp', return_value=START_TS + 2),
        patch.object(node, 'get_archive_call_order', return_value=[object()]),
        patch.object(node, '_query', side_effect=[0, 19_999_885_012_506_812]) as query,
    ):
        result = assert_proper_sync_response_with_result(requests.post(url, json=payload))
        assert [call.kwargs['block_identifier'] for call in query.call_args_list] == [41, 42]
        assert result['status'] == 'discrepancy'
        assert result['direction_mismatch'] is True
        assert result['decoded_change'] == '-0.011'
        assert result['onchain_change'] == '0.019999885012506812'
        assert result['attribution'] == 'block_only'
        assert len(result['transactions']) == 2

    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(node, 'get_block_timestamp', return_value=START_TS + 2),
        patch.object(node, 'get_archive_call_order', return_value=[object()]),
        patch.object(node, 'call_contract', return_value=2_000_000) as contract,
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            url, json=payload | {'asset': A_USDC.identifier},
        ))
        assert result['status'] == 'match'
        assert result['balance_before'] == result['balance_after'] == '2'
        assert [call.kwargs['block_identifier'] for call in contract.call_args_list] == [41, 42]
        assert result['transactions'] == []

    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(
            node, 'query_archive_balance',
            side_effect=RemoteError('pruned', cause=FailureCause.NETWORK),
        ),
    ):
        response = requests.post(url, json=payload)
        assert response.status_code == HTTPStatus.CONFLICT
        assert response.json()['result']['code'] == 'archive_data_unavailable'


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
@pytest.mark.parametrize(('asset', 'before', 'after'), [(A_LEND, 100, 0), (A_AAVE, 0, 1)])
def test_compare_onchain_token_upgrade(
        rotkehlchen_api_server: APIServer,
        asset: Asset,
        before: int,
        after: int,
) -> None:
    """Archive balanceOf reads only one contract, even when balances track its replacement."""
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    node = rotki.chains_aggregator.ethereum.node_inquirer
    transaction = replace(
        make_ethereum_transaction(tx_hash=make_evm_tx_hash(), timestamp=START_TS),
        block_number=42,
    )
    with db.user_write() as cursor:
        DBEvmTx(db).add_transactions(cursor, [transaction], relevant_address=None)
        DBHistoryEvents(db).add_history_events(write_cursor=cursor, history=[
            EvmEvent(
                tx_ref=transaction.tx_hash,
                sequence_index=index,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                event_type=event_type,
                event_subtype=HistoryEventSubType.NONE,
                asset=token,
                amount=FVal(amount),
                location_label=transaction.from_address,
            ) for index, event_type, token, amount in (
                (0, HistoryEventType.SPEND, A_LEND, 100),
                (1, HistoryEventType.RECEIVE, A_AAVE, 1),
            )
        ])

    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(node, 'get_block_timestamp', return_value=START_TS),
        patch.object(node, 'get_archive_call_order', return_value=[object()]),
        patch.object(node, 'call_contract', side_effect=[before * 10**18, after * 10**18]),
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainbalancechangesresource'),
            json={
                'evm_chain': 'ethereum', 'address': transaction.from_address,
                'asset': asset.identifier, 'block_number': transaction.block_number,
            },
        ))
    assert result['decoded_change'] == result['onchain_change'] == str(after - before)
    assert result['status'] == 'match'
    assert result['direction_mismatch'] is False


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('have_decoders', [True])
@pytest.mark.parametrize('ethereum_manager_connect_at_start', [()])
def test_compare_onchain_validator_withdrawal(rotkehlchen_api_server: APIServer) -> None:
    rotki = rotkehlchen_api_server.rest_api.rotkehlchen
    db = rotki.data.db
    node = rotki.chains_aggregator.ethereum.node_inquirer
    address = make_evm_address()
    track_blockchain_account(db, address)
    withdrawal = EthWithdrawalEvent(
        validator_index=42, timestamp=ts_sec_to_ms(START_TS), amount=FVal('0.017348384'),
        withdrawal_address=address, is_exit=False,
    )
    with db.user_write() as cursor:
        DBHistoryEvents(db).add_history_events(write_cursor=cursor, history=[
            withdrawal,
            EthWithdrawalEvent(
                validator_index=43, timestamp=ts_sec_to_ms(DAY_AFTER_START_TS), amount=ONE,
                withdrawal_address=address, is_exit=False,
            ),
        ])

    with (
        patch.object(node, 'has_archive_node', return_value=True),
        patch.object(node, 'get_block_timestamp', return_value=START_TS),
        patch.object(node, 'query_archive_balance', side_effect=[ONE, ONE + withdrawal.amount]),
    ):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'onchainbalancechangesresource'),
            json={
                'evm_chain': 'ethereum', 'address': address, 'asset': 'ETH',
                'block_number': 18573000,
            },
        ))
    assert result['status'] == 'match'
    assert result['decoded_change'] == result['onchain_change'] == '0.017348384'
    assert result['transactions'] == [
        {'group_identifier': withdrawal.group_identifier, 'net_amount': '0.017348384'},
    ]


@pytest.mark.parametrize('start_with_valid_premium', [True])
@pytest.mark.parametrize('legacy', [False, True])
def test_netvalue_liquidation_without_wallet_transfer(
        rotkehlchen_api_server: APIServer,
        legacy: bool,
) -> None:
    """A Compound settlement changes only debt. It must still create a chart point."""
    db = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    address = make_evm_address()
    with db.user_write() as cursor:
        DBHistoryEvents(db).add_history_events(write_cursor=cursor, history=[
            EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(START_TS),
                location=LOCATION_ETHEREUM,
                location_label=address,
                event_type=HistoryEventType.RECEIVE,
                event_subtype=HistoryEventSubType.GENERATE_DEBT,
                asset=A_USDC,
                amount=FVal(100),
                counterparty=CPT_COMPOUND_V3,
            ), EvmEvent(
                tx_ref=make_evm_tx_hash(),
                sequence_index=0,
                timestamp=ts_sec_to_ms(Timestamp(START_TS + DAY_IN_SECONDS)),
                location=LOCATION_ETHEREUM,
                location_label=address,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.PAYBACK_DEBT,
                asset=A_USDC,
                amount=FVal(102),
                counterparty=CPT_COMPOUND_V3,
                extra_data=None if legacy else {'is_liquidation': True},
                notes='Repay 102 USDC in a Compound v3 liquidation' if legacy else None,
            ),
        ])
    assert process_historical_balances(db, db.msg_aggregator)
    for changes_only in (True, False):
        result = assert_proper_sync_response_with_result(requests.post(
            api_url_for(rotkehlchen_api_server, 'historicalnetvalueresource'),
            json={'changes_only': changes_only},
        ))
        holding = {A_USDC.identifier: '100'}
        assert result['values'] == [holding, {} if changes_only else holding]
        assert result['debts'] == [holding, {A_USDC.identifier: '0'}]
        assert result['times'][1] - result['times'][0] == DAY_IN_SECONDS
        assert result['processing_stops'] == 0
