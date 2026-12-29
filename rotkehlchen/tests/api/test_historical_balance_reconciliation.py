"""Consumer-visible regressions for GET /balances/historical/reconciliation.

The setup helpers live in rotkehlchen.tests.utils.reconciliation so the same states can be
seeded in an isolated fixture server or the performance benchmark.
"""
from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
import requests

from rotkehlchen.assets.asset import Asset
from rotkehlchen.constants.assets import A_DAI, A_ETH, A_ETH2
from rotkehlchen.db.cache import DBCacheStatic
from rotkehlchen.db.settings import ModifiableDBSettings
from rotkehlchen.history.data_issues.bucket_checks import (
    BALANCE_CHECK_MAX_AGE,
    BucketReason,
    BucketStatus,
)
from rotkehlchen.history.data_issues.constants import IssueState
from rotkehlchen.locations.constants import (
    LOCATION_BANKS,
    LOCATION_BITCOIN,
    LOCATION_ETHEREUM,
    LOCATION_EXTERNAL,
    LOCATION_LOOPRING,
    LOCATION_OPTIMISM,
)
from rotkehlchen.tests.utils.api import (
    api_url_for,
    assert_proper_sync_response_with_result,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1, TEST_ADDR2
from rotkehlchen.tests.utils.factories import make_evm_address, make_evm_tx_hash
from rotkehlchen.tests.utils.reconciliation import (
    add_balance_bucket,
    add_check,
    add_complete_sync,
    add_empty_event,
    add_mismatch_issue,
    add_negative_balance_issue,
    add_observation,
    add_stop,
    clear_stale_marker,
    ignore_asset,
    latest_observation_id,
    seed_reconciliation_scenarios,
    set_stale_marker,
    track_blockchain_account,
)
from rotkehlchen.types import SupportedBlockchain
from rotkehlchen.utils.misc import ts_now, ts_sec_to_ms

pytestmark = [
    pytest.mark.parametrize('use_clean_caching_directory', [True]),
    pytest.mark.parametrize('ethereum_accounts', [[TEST_ADDR1, TEST_ADDR2]]),
]

if TYPE_CHECKING:
    from rotkehlchen.api.server import APIServer
    from rotkehlchen.locations.types import LocationIdentifier


def _report(server: APIServer, **params: object) -> dict:
    return assert_proper_sync_response_with_result(requests.get(
        api_url_for(server, 'historicalbalancesreconciliationresource'),
        json=params or None,
    ))


def _account(result: dict, location: str, label: str) -> dict:
    return next(
        account for account in result['accounts']
        if account['location'] == location and account['location_label'] == label
    )


def _bucket(account: dict, asset: str, protocol: str | None = None) -> dict:
    return next(
        bucket for bucket in account['buckets']
        if bucket['asset'] == asset and bucket['protocol'] == protocol
    )


def test_recovery_targets_missing_receipts_and_token_coverage(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    for address in (TEST_ADDR1, TEST_ADDR2):
        add_complete_sync(database, address, now)
        add_observation(database, address, A_ETH, '1', now)
    add_balance_bucket(database, TEST_ADDR2, '0', now - 1, asset=A_DAI)
    with database.user_write() as cursor:
        cursor.execute(
            'INSERT INTO evm_transactions(tx_hash, chain_id, timestamp, block_number, '
            'from_address, to_address, value, gas, gas_price, gas_used, input_data, nonce) '
            'VALUES (?, ?, ?, 1, ?, ?, "0", "21000", "1", "21000", "", 0)',
            (make_evm_tx_hash(), SupportedBlockchain.ETHEREUM.to_chain_id().serialize_for_db(),
             now, TEST_ADDR1, TEST_ADDR2),
        )
        cursor.execute(
            'INSERT INTO evmtx_address_mappings(tx_id, address) VALUES (last_insert_rowid(), ?)',
            (TEST_ADDR1,),
        )

    result = _report(rotkehlchen_api_server)
    assert 'history_pending_decoding' in result['pending_reasons']
    assert 'asset_coverage_missing' in result['pending_reasons']
    assert result['recovery'] == [{
        'chain': 'eth', 'decode': True, 'refresh': True, 'detect_addresses': [TEST_ADDR2],
    }]


def test_sold_nft_does_not_request_detection(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    add_complete_sync(database, TEST_ADDR1, now)
    add_observation(database, TEST_ADDR1, A_ETH, '1', now)
    nft = Asset(f'eip155:1/erc721:{TEST_ADDR2}/42')
    with database.user_write() as cursor:
        database.add_asset_identifiers(cursor, [nft.identifier])
    add_balance_bucket(database, TEST_ADDR1, '0', now - 1, asset=nft)

    result = _report(rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1)
    bucket = _bucket(_account(result, LOCATION_ETHEREUM, TEST_ADDR1), nft.identifier)
    assert bucket['observed_balance'] is None
    assert 'asset_coverage_missing' in bucket['reasons']
    assert result['recovery'] == []


def test_recovery_uses_each_current_observation(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    expired = now - BALANCE_CHECK_MAX_AGE - 1
    for address in (TEST_ADDR1, TEST_ADDR2):
        add_complete_sync(database, address, now)
        add_observation(database, address, A_ETH, '5', expired)
        add_check(
            database, address, observed_at=expired,
            observation_id=latest_observation_id(database, address, A_ETH),
        )
    add_observation(database, TEST_ADDR2, A_ETH, '5', now)
    result = _report(rotkehlchen_api_server)
    assert {'result_expired', 'observation_superseded'} <= set(result['pending_reasons'])
    assert result['recovery'] == [{
        'chain': 'eth', 'decode': False, 'refresh': True, 'detect_addresses': [],
    }]
    add_observation(database, TEST_ADDR1, A_ETH, '5', now)
    assert _report(rotkehlchen_api_server)['recovery'] == []


def test_summary_counts_and_scoped_detail(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    seeded = seed_reconciliation_scenarios(database, (TEST_ADDR1, TEST_ADDR2))

    result = _report(rotkehlchen_api_server)
    assert result['stale'] is False
    assert result['processing'] is False
    assert result['buckets_total'] == 6
    assert 'never_compared' in result['pending_reasons']
    assert result['totals'] == {
        'reconciled': 1,
        'mismatch': 1,
        'blocked': 1,
        'pending': 1,
        'not_compared': 2,
    }
    assert {account['location'] for account in result['accounts']} == {
        LOCATION_ETHEREUM, LOCATION_OPTIMISM, 'kraken',
    }
    assert 'buckets' not in result['accounts'][0]  # lazy: only a scoped request expands
    main_account = _account(result, LOCATION_ETHEREUM, TEST_ADDR1)
    assert main_account['counts'] == {
        'reconciled': 1,
        'mismatch': 0,
        'blocked': 0,
        'pending': 0,
        'not_compared': 1,
    }
    assert main_account['last_compared_at'] is not None
    assert main_account['last_event_ts'] is not None
    assert main_account['history_synced_to'] is not None
    assert _account(result, LOCATION_ETHEREUM, TEST_ADDR2)['counts'][BucketStatus.MISMATCH] == 1
    pending_account = seeded['never_compared']['account']
    pending_counts = _account(result, LOCATION_ETHEREUM, pending_account)['counts']
    assert pending_counts[BucketStatus.PENDING] == 1
    exchange = _account(result, 'kraken', 'kraken account')
    assert exchange['is_exchange'] is True
    assert exchange['counts'][BucketStatus.NOT_COMPARED] == 1
    assert _account(result, LOCATION_OPTIMISM, TEST_ADDR1)['counts'][BucketStatus.BLOCKED] == 1

    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    assert len(scoped['accounts']) == 1
    # location/location_label scope the totals; the status filter is what never changes them.
    assert scoped['totals'] == {
        'reconciled': 1,
        'mismatch': 0,
        'blocked': 0,
        'pending': 0,
        'not_compared': 1,
    }
    account = scoped['accounts'][0]
    assert account['pagination'] == {'limit': 50, 'offset': 0, 'total': 2}
    assert len(account['buckets']) == 2
    reconciled = _bucket(account, A_ETH.identifier)
    assert reconciled['status'] == BucketStatus.RECONCILED
    assert reconciled['reasons'] == []
    assert reconciled['derived_balance'] == '5'
    assert reconciled['observed_balance'] == '5'
    assert reconciled['check']['derived_balance'] == '5'
    assert reconciled['check']['observed_balance'] == '5'
    assert reconciled['accrues_interest'] is False
    assert reconciled['check']['accrued_interest'] is None
    assert reconciled['check']['delta'] == '0'
    assert reconciled['observed_at'] is not None
    assert reconciled['check']['compared_at'] is not None
    assert reconciled['last_event_ts'] is not None
    assert reconciled['stop'] is None

    mismatch_scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR2,
    )['accounts'][0]
    mismatch = next(
        bucket for bucket in mismatch_scoped['buckets']
        if bucket['status'] == BucketStatus.MISMATCH
    )
    assert mismatch['asset'] in {seeded['mismatch']['asset'], A_ETH.identifier}
    assert mismatch['check']['delta'] == seeded['mismatch']['delta']
    protocol = _bucket(account, A_ETH.identifier, 'aave-v3')
    assert protocol['status'] == BucketStatus.NOT_COMPARED
    assert protocol['reasons'] == ['protocol_bucket', 'never_compared']
    assert protocol['observed_balance'] is None


def test_status_filter_and_pagination_keep_totals(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    seed_reconciliation_scenarios(database, (TEST_ADDR1, TEST_ADDR2))

    unfiltered = _report(rotkehlchen_api_server)
    scoped_unfiltered = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    filtered = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        status='reconciled',
    )
    # The status filter filters rows only; the scoped totals do not change with it.
    assert filtered['totals'] == scoped_unfiltered['totals']
    assert scoped_unfiltered['totals'] != unfiltered['totals']
    account = filtered['accounts'][0]
    assert account['counts'][BucketStatus.RECONCILED] == 1  # counts stay unfiltered
    assert account['counts'][BucketStatus.MISMATCH] == 0
    assert account['counts'][BucketStatus.NOT_COMPARED] == 1
    assert [bucket['status'] for bucket in account['buckets']] == ['reconciled']
    assert account['pagination']['total'] == 1

    paged = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        limit=1,
        offset=1,
    )
    account = paged['accounts'][0]
    assert len(account['buckets']) == 1
    assert account['pagination'] == {'limit': 1, 'offset': 1, 'total': 2}
    assert paged['totals'] == scoped_unfiltered['totals']

    invalid = requests.get(
        api_url_for(rotkehlchen_api_server, 'historicalbalancesreconciliationresource'),
        json={'status': 'not_a_status'},
    )
    assert invalid.status_code == HTTPStatus.BAD_REQUEST


def test_blocked_bucket_with_no_metric_keeps_dismissed_issue(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    seeded = seed_reconciliation_scenarios(database, (TEST_ADDR1, TEST_ADDR2))

    result = _report(
        rotkehlchen_api_server,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR1,
    )
    account = result['accounts'][0]
    assert account['counts'][BucketStatus.BLOCKED] == 1
    bucket = account['buckets'][0]
    assert bucket['status'] == BucketStatus.BLOCKED
    assert bucket['derived_balance'] is None  # failed processing, never a synthetic zero
    assert bucket['observed_balance'] is None
    assert bucket['check'] is None
    assert bucket['stop']['event_identifier'] == seeded['blocked']['event_identifier']
    assert bucket['stop']['event_timestamp'] == ts_sec_to_ms(seeded['blocked']['event_ts'])
    assert bucket['stop']['derived_balance_before_event'] == '1'
    assert bucket['stop']['negative_amount'] == '-2'
    with database.conn.read_ctx() as cursor:
        group_identifier = cursor.execute(
            'SELECT group_identifier FROM history_events WHERE identifier = ?',
            (seeded['blocked']['event_identifier'],),
        ).fetchone()[0]
    assert bucket['stop']['group_identifier'] == group_identifier
    assert bucket['issue_id'] == seeded['blocked']['issue_id']
    assert result['totals'][BucketStatus.BLOCKED] == 1

    # The issue is dismissed, which does not clear or hide the stop.
    with database.conn.read_ctx() as cursor:
        state = cursor.execute(
            'SELECT state FROM data_issues WHERE id = ?',
            (seeded['blocked']['issue_id'],),
        ).fetchone()[0]
    assert state == IssueState.DISMISSED.value


def test_unknown_sides_stay_null_and_never_compared_is_pending(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_balance_bucket(database, TEST_ADDR1, '4', ts_now() - 3_600)
    add_empty_event(database, TEST_ADDR1, ts_now() - 1_800)  # event with no metric yet
    add_complete_sync(database, TEST_ADDR1, ts_now() - 10)

    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    assert scoped['processing'] is True  # an event without a metric means processing is due
    bucket = scoped['accounts'][0]['buckets'][0]
    assert bucket['status'] == BucketStatus.PENDING
    assert BucketReason.NEVER_COMPARED in bucket['reasons']
    assert bucket['observed_balance'] is None  # no observation, not zero
    assert bucket['check'] is None
    assert bucket['derived_balance'] == '4'
    assert scoped['totals'][BucketStatus.PENDING] == 1


def test_ignored_assets_and_untracked_accounts_are_out_of_scope(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    seed_reconciliation_scenarios(database, (TEST_ADDR1, TEST_ADDR2))
    ignore_asset(database, A_ETH2)
    untracked = make_evm_address()
    add_balance_bucket(database, untracked, '9', ts_now() - 3_600)

    result = _report(rotkehlchen_api_server)
    assert result['buckets_total'] == 5
    assert untracked not in {account['location_label'] for account in result['accounts']}
    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    assert A_ETH2.identifier not in {
        bucket['asset'] for bucket in scoped['accounts'][0]['buckets']
    }


def test_stale_history_turns_a_saved_match_pending_but_not_a_blocked_bucket(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    seed_reconciliation_scenarios(database, (TEST_ADDR1, TEST_ADDR2))
    set_stale_marker(database, ts_now() - 100)

    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    assert scoped['stale'] is True
    account = scoped['accounts'][0]
    reconciled = _bucket(account, A_ETH.identifier)
    assert reconciled['status'] == BucketStatus.PENDING
    assert BucketReason.DERIVED_HISTORY_STALE in reconciled['reasons']
    assert account['counts'][BucketStatus.PENDING] == 1
    assert account['counts'][BucketStatus.RECONCILED] == 0

    blocked = _report(
        rotkehlchen_api_server,
        location=LOCATION_OPTIMISM,
        location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]
    assert blocked['status'] == BucketStatus.BLOCKED
    assert BucketReason.DERIVED_HISTORY_STALE in blocked['reasons']

    clear_stale_marker(database)
    restored = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )
    assert _bucket(restored['accounts'][0], A_ETH.identifier)['status'] == BucketStatus.RECONCILED


def test_replaced_observation_supersedes_a_saved_check(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    event_id = add_balance_bucket(database, TEST_ADDR1, '5', now - 3_600)
    add_complete_sync(database, TEST_ADDR1, now)
    add_observation(database, TEST_ADDR1, A_ETH, '5', now - 120)
    with database.conn.read_ctx() as cursor:
        first_observation_id = cursor.execute(
            'SELECT observation_id FROM wallet_balance_observations WHERE address = ?',
            (TEST_ADDR1,),
        ).fetchone()[0]
    add_check(
        database=database,
        address=TEST_ADDR1,
        derived_balance='5',
        observed_balance='5',
        observed_at=now - 120,
        latest_event_identifier=event_id,
        observation_id=first_observation_id,
    )
    assert _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]['status'] == BucketStatus.RECONCILED

    # A second successful query within the same second replaces the observation identity.
    add_observation(database, TEST_ADDR1, A_ETH, '5', now - 120)
    bucket = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]
    assert bucket['status'] == BucketStatus.PENDING
    assert BucketReason.OBSERVATION_SUPERSEDED in bucket['reasons']


def test_issue_links_use_the_exact_bucket_and_stopping_event(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    _treat_eth2_as_eth(database, enabled=False)  # keep the ETH2 issue bucket separate
    now = ts_now()
    for address in (TEST_ADDR1, TEST_ADDR2):
        event_id = add_balance_bucket(database, address, '5', now - 3_600)
        add_observation(database, address, A_ETH, '7', now - 120)
        add_complete_sync(database, address, now)
        add_check(
            database=database,
            address=address,
            derived_balance='5',
            observed_balance='7',
            observed_at=now - 120,
            latest_event_identifier=event_id,
            observation_id=latest_observation_id(database, address, A_ETH),
        )
    first_issue = add_mismatch_issue(database, TEST_ADDR1)
    second_issue = add_mismatch_issue(database, TEST_ADDR2)
    add_mismatch_issue(database, TEST_ADDR1, asset=A_ETH2)  # another bucket, same account

    result = _report(rotkehlchen_api_server)
    assert _account(result, LOCATION_ETHEREUM, TEST_ADDR1)['counts'][BucketStatus.MISMATCH] == 1
    first = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]
    second = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR2,
    )['accounts'][0]['buckets'][0]
    assert first['issue_id'] == first_issue
    assert second['issue_id'] == second_issue

    # A negative-balance issue that is not the stopping event must not be linked to the stop.
    track_blockchain_account(database, TEST_ADDR1, SupportedBlockchain.OPTIMISM)
    add_balance_bucket(database, TEST_ADDR1, '1', now - 3_600, location=LOCATION_OPTIMISM)
    stop_event = add_empty_event(database, TEST_ADDR1, now - 3_000, location=LOCATION_OPTIMISM)
    other_event = add_empty_event(database, TEST_ADDR1, now - 2_000, location=LOCATION_OPTIMISM)
    add_stop(
        database=database,
        address=TEST_ADDR1,
        event_identifier=stop_event,
        event_timestamp=now - 3_000,
        location=LOCATION_OPTIMISM,
    )
    add_negative_balance_issue(
        database=database,
        address=TEST_ADDR1,
        event_identifier=other_event,
        location=LOCATION_OPTIMISM,
    )
    blocked = _report(
        rotkehlchen_api_server, location=LOCATION_OPTIMISM, location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]
    assert blocked['status'] == BucketStatus.BLOCKED
    assert blocked['issue_id'] is None


def test_non_evm_bucket_is_not_compared(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    bitcoin_address = 'bc1qtestaddress'
    track_blockchain_account(database, bitcoin_address, SupportedBlockchain.BITCOIN)
    add_balance_bucket(
        database=database,
        address=bitcoin_address,
        amount='1',
        ts=ts_now() - 3_600,
        location=LOCATION_BITCOIN,
    )

    result = _report(
        rotkehlchen_api_server,
        location=LOCATION_BITCOIN,
        location_label=bitcoin_address,
    )
    bucket = result['accounts'][0]['buckets'][0]
    assert bucket['status'] == BucketStatus.NOT_COMPARED
    assert BucketReason.NON_EVM_CHAIN in bucket['reasons']
    assert bucket['derived_balance'] == '1'  # a metric exists; only comparison is unsupported


@pytest.mark.parametrize('location', [LOCATION_EXTERNAL, LOCATION_BANKS, LOCATION_LOOPRING])
@pytest.mark.parametrize('stale', [False, True])
def test_unsupported_location_is_not_compared(
        rotkehlchen_api_server: APIServer,
        location: LocationIdentifier,
        stale: bool,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_balance_bucket(
        database=database,
        address=(label := 'imported account'),
        amount='1',
        ts=(timestamp := ts_now() - 3_600),
        location=location,
    )
    if stale:
        set_stale_marker(database, timestamp)

    summary = _report(rotkehlchen_api_server)
    assert summary['totals'][BucketStatus.NOT_COMPARED] == 1
    assert summary['totals'][BucketStatus.PENDING] == 0
    assert _account(summary, location, label)['counts'][BucketStatus.NOT_COMPARED] == 1
    bucket = _report(
        rotkehlchen_api_server, location=location, location_label=label,
    )['accounts'][0]['buckets'][0]
    assert bucket['status'] == BucketStatus.NOT_COMPARED
    assert 'unsupported_location' in bucket['reasons']
    assert bucket['derived_balance'] == '1'


def test_tracked_account_without_buckets_is_still_listed(
        rotkehlchen_api_server: APIServer,
) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    fresh_address = make_evm_address()
    track_blockchain_account(database, fresh_address)  # tracked but never synced or queried

    result = _report(rotkehlchen_api_server)
    account = _account(result, LOCATION_ETHEREUM, fresh_address)
    assert account['counts'] == {
        'reconciled': 0,
        'mismatch': 0,
        'blocked': 0,
        'pending': 0,
        'not_compared': 0,
    }
    assert account['last_compared_at'] is None
    assert account['last_event_ts'] is None
    assert account['history_synced_to'] is None
    assert result['buckets_total'] == 0
    # Both fixture accounts are tracked too, so an empty list really would mean "no accounts".
    assert len(result['accounts']) == 3

    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=fresh_address,
    )
    assert scoped['accounts'][0]['buckets'] == []
    assert scoped['accounts'][0]['pagination'] == {'limit': 50, 'offset': 0, 'total': 0}


def test_null_label_account_is_expandable(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    add_balance_bucket(
        database=database,
        address=None,
        amount='3',
        ts=ts_now() - 3_600,
        protocol='aave-v3',
    )

    summary = _report(rotkehlchen_api_server)
    account = next(
        account for account in summary['accounts']
        if account['location'] == LOCATION_ETHEREUM and account['location_label'] is None
    )
    assert account['counts']['not_compared'] == 1
    assert 'buckets' not in account

    # An empty location_label is the explicit scope of the null-label account.
    scoped = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label='',
    )
    assert len(scoped['accounts']) == 1
    assert scoped['accounts'][0]['location_label'] is None
    assert scoped['accounts'][0]['pagination'] == {'limit': 50, 'offset': 0, 'total': 1}
    assert scoped['accounts'][0]['buckets'][0]['protocol'] == 'aave-v3'

    # Without a location the empty label is not an account scope, so no buckets are returned.
    unscoped = _report(rotkehlchen_api_server, location_label='')
    assert all('buckets' not in account for account in unscoped['accounts'])


def _treat_eth2_as_eth(database, enabled: bool = True) -> None:
    with database.user_write() as write_cursor:
        database.set_settings(
            write_cursor=write_cursor,
            settings=ModifiableDBSettings(treat_eth2_as_eth=enabled),
        )


def test_eth2_stop_blocks_a_folded_eth_match(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    _treat_eth2_as_eth(database)
    now = ts_now()
    event_id = add_balance_bucket(database, TEST_ADDR1, '5', now - 3_600)
    add_observation(database, TEST_ADDR1, A_ETH, '5', now - 120)
    add_complete_sync(database, TEST_ADDR1, now)
    add_check(
        database=database,
        address=TEST_ADDR1,
        derived_balance='5',
        observed_balance='5',
        observed_at=now - 120,
        latest_event_identifier=event_id,
        observation_id=latest_observation_id(database, TEST_ADDR1, A_ETH),
    )
    baseline = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1,
    )['accounts'][0]
    assert _bucket(baseline, A_ETH.identifier)['status'] == BucketStatus.RECONCILED

    # A pass that ran with the setting off recorded the stop under ETH2.
    stop_event = add_empty_event(database, TEST_ADDR1, now - 3_000)
    add_stop(
        database=database,
        address=TEST_ADDR1,
        event_identifier=stop_event,
        event_timestamp=now - 3_000,
        asset=A_ETH2,
    )
    scoped = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1,
    )
    account = scoped['accounts'][0]
    assert len(account['buckets']) == 1  # one folded bucket, not an ETH2 stop beside it
    bucket = account['buckets'][0]
    assert bucket['asset'] == A_ETH.identifier
    assert bucket['status'] == BucketStatus.BLOCKED
    assert bucket['derived_balance'] == '5'
    assert bucket['issue_id'] is None  # the stop predates any issue for it
    assert account['counts'][BucketStatus.BLOCKED] == 1
    assert scoped['totals'][BucketStatus.BLOCKED] == 1
    assert scoped['totals'][BucketStatus.RECONCILED] == 0


def test_negative_issues_link_only_their_own_bucket(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    stop_event = add_empty_event(database, TEST_ADDR1, now - 3_000)
    add_stop(
        database=database,
        address=TEST_ADDR1,
        event_identifier=stop_event,
        event_timestamp=now - 3_000,
    )
    add_stop(
        database=database,
        address=TEST_ADDR1,
        event_identifier=stop_event,
        event_timestamp=now - 3_000,
        protocol='aave-v3',
    )
    wallet_issue = add_negative_balance_issue(database, TEST_ADDR1, stop_event)
    protocol_issue = add_negative_balance_issue(
        database=database,
        address=TEST_ADDR1,
        event_identifier=stop_event,
        protocol='aave-v3',
    )
    # A stop without any issue keeps its blocked row and stays unlinked.
    orphan_event = add_empty_event(database, TEST_ADDR2, now - 3_000)
    add_stop(
        database=database,
        address=TEST_ADDR2,
        event_identifier=orphan_event,
        event_timestamp=now - 3_000,
    )

    account = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1,
    )['accounts'][0]
    assert _bucket(account, A_ETH.identifier)['status'] == BucketStatus.BLOCKED
    assert _bucket(account, A_ETH.identifier)['issue_id'] == wallet_issue
    assert _bucket(account, A_ETH.identifier, 'aave-v3')['status'] == BucketStatus.BLOCKED
    assert _bucket(account, A_ETH.identifier, 'aave-v3')['issue_id'] == protocol_issue
    orphan = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR2,
    )['accounts'][0]['buckets'][0]
    assert orphan['status'] == BucketStatus.BLOCKED
    assert orphan['issue_id'] is None


def test_mismatch_issue_is_linked_after_asset_folding(rotkehlchen_api_server: APIServer) -> None:
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    _treat_eth2_as_eth(database)
    now = ts_now()
    event_id = add_balance_bucket(database, TEST_ADDR1, '5', now - 3_600)
    add_observation(database, TEST_ADDR1, A_ETH, '7', now - 120)
    add_complete_sync(database, TEST_ADDR1, now)
    add_check(
        database=database,
        address=TEST_ADDR1,
        derived_balance='5',
        observed_balance='7',
        observed_at=now - 120,
        latest_event_identifier=event_id,
        observation_id=latest_observation_id(database, TEST_ADDR1, A_ETH),
    )
    issue_id = add_mismatch_issue(database, TEST_ADDR1, asset=A_ETH2)

    bucket = _report(
        rotkehlchen_api_server, location=LOCATION_ETHEREUM, location_label=TEST_ADDR1,
    )['accounts'][0]['buckets'][0]
    assert bucket['asset'] == A_ETH.identifier
    assert bucket['status'] == BucketStatus.MISMATCH
    assert bucket['issue_id'] == issue_id


def test_asset_filter_scopes_summary_accounts_and_bucket_rows(
        rotkehlchen_api_server: APIServer,
) -> None:
    """Filtering by asset narrows both summary accounts and scoped bucket rows by id, address, symbol, or name."""  # noqa: E501
    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    usdc_id = 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'
    unknown_asset = Asset('UNKNOWN_CUSTOM_TOKEN')
    with database.user_write() as write_cursor:
        write_cursor.execute(
            'INSERT INTO assets(identifier) VALUES (?)',
            (unknown_asset.identifier,),
        )
    empty_account = make_evm_address()
    track_blockchain_account(database, empty_account)
    add_balance_bucket(database, TEST_ADDR1, '5', now - 3_600, asset=A_ETH)
    add_balance_bucket(database, TEST_ADDR2, '3', now - 3_600, asset=A_ETH)
    add_balance_bucket(database, TEST_ADDR2, '100', now - 3_600, asset=Asset(usdc_id))
    add_balance_bucket(database, TEST_ADDR2, '7', now - 3_600, asset=unknown_asset)

    # Exact identifier match in summary omits accounts without a matching bucket
    by_id = _report(rotkehlchen_api_server, asset=usdc_id)
    assert by_id['buckets_total'] == 1
    assert [(a['location'], a['location_label']) for a in by_id['accounts']] == [
        (LOCATION_ETHEREUM, TEST_ADDR2),
    ]

    # Case-insensitive contract address substring match works
    by_address = _report(
        rotkehlchen_api_server,
        asset='0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48',
    )
    assert by_address['buckets_total'] == 1
    assert [a['location_label'] for a in by_address['accounts']] == [TEST_ADDR2]

    # Case-insensitive symbol match narrows scoped buckets and counts (excludes ETH/unknown)
    by_symbol = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR2,
        asset='usdc',
    )
    assert by_symbol['buckets_total'] == 1
    assert len(by_symbol['accounts']) == 1
    assert sum(by_symbol['accounts'][0]['counts'].values()) == 1
    assert [bucket['asset'] for bucket in by_symbol['accounts'][0]['buckets']] == [usdc_id]
    assert by_symbol['accounts'][0]['pagination']['total'] == 1

    # Case-insensitive name match works and safely skips unknown asset identifiers
    by_name = _report(rotkehlchen_api_server, asset='usd coin')
    assert by_name['buckets_total'] == 1
    assert [a['location_label'] for a in by_name['accounts']] == [TEST_ADDR2]

    # Scoped account with non-matching asset returns no accounts and zero totals
    scoped_empty = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
        asset='usdc',
    )
    assert scoped_empty['buckets_total'] == 0
    assert scoped_empty['accounts'] == []

    # Non-matching asset returns no accounts and zero totals
    empty = _report(rotkehlchen_api_server, asset='nonexistent_token_xyz')
    assert empty['buckets_total'] == 0
    assert empty['accounts'] == []

    # Empty or whitespace-only asset behaves as unfiltered (keeps tracked empty accounts)
    for blank_asset in ('', '   '):
        unfiltered = _report(rotkehlchen_api_server, asset=blank_asset)
        assert unfiltered['buckets_total'] == 4
        assert {a['location_label'] for a in unfiltered['accounts']} == {
            TEST_ADDR1,
            TEST_ADDR2,
            empty_account,
        }


def test_reconciliation_reports_processing_while_detection_is_blocked(
        rotkehlchen_api_server: APIServer,
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconciliation reports processing=True whenever Check now would be rejected."""
    task_manager = rotkehlchen_api_server.rest_api.rotkehlchen.task_manager
    assert task_manager is not None

    monkeypatch.setattr(task_manager, 'is_current_balance_detection_blocked', lambda: False)
    idle_report = _report(rotkehlchen_api_server)
    assert idle_report['processing'] is False
    assert idle_report['check_blocker'] == 'never_processed'

    db = task_manager.database
    with db.user_write() as cursor:
        db.set_static_cache(cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, ts_now())
        db.set_static_cache(cursor, DBCacheStatic.INCOMPLETE_BALANCE_METRICS, ts_now())
    interrupted = _report(rotkehlchen_api_server)
    assert interrupted['stale'] is True
    assert interrupted['check_blocker'] == 'stale'

    monkeypatch.setattr(task_manager, 'is_current_balance_detection_blocked', lambda: True)
    busy_report = _report(rotkehlchen_api_server)
    assert busy_report['processing'] is True
    assert busy_report['check_blocker'] == 'busy'


def test_accrued_interest_serialization_and_pending_reasons(
        rotkehlchen_api_server: APIServer,
) -> None:
    """API exposes accrued_interest and unexplained delta on check, plus interest pending reasons."""  # noqa: E501
    from eth_utils import to_canonical_address

    from rotkehlchen.assets.types import AssetFlag
    from rotkehlchen.assets.utils import get_or_create_evm_token
    from rotkehlchen.chain.evm.decoding.aave.constants import CPT_AAVE_V3, MINT
    from rotkehlchen.db.evmtx import DBEvmTx
    from rotkehlchen.globaldb.handler import GlobalDBHandler
    from rotkehlchen.history.data_issues.detectors.current_balance import (
        CurrentBalanceMismatchDetector,
    )
    from rotkehlchen.types import ChainID, EvmTransaction, Timestamp, TokenKind

    database = rotkehlchen_api_server.rest_api.rotkehlchen.data.db
    now = ts_now()
    ray = 10 ** 27

    debt_token = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=6,
        name='Aave Ethereum Variable Debt USDC',
        symbol='variableDebtEthUSDC',
        protocol=CPT_AAVE_V3,
    )
    GlobalDBHandler.set_asset_flag(debt_token.identifier, AssetFlag.ACCRUING_INTEREST_DEBT, enabled=True)  # noqa: E501

    atoken_missing_idx = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=6,
        name='Aave Ethereum USDC',
        symbol='aEthUSDC',
        protocol=CPT_AAVE_V3,
    )
    GlobalDBHandler.set_asset_flag(atoken_missing_idx.identifier, AssetFlag.ACCRUING_INTEREST_SUPPLY, enabled=True)  # noqa: E501

    atoken_missing_anchor = get_or_create_evm_token(
        userdb=database,
        evm_address=make_evm_address(),
        chain_id=ChainID.ETHEREUM,
        token_kind=TokenKind.ERC20,
        decimals=6,
        name='Aave Ethereum DAI',
        symbol='aEthDAI',
        protocol=CPT_AAVE_V3,
    )
    GlobalDBHandler.set_asset_flag(atoken_missing_anchor.identifier, AssetFlag.ACCRUING_INTEREST_SUPPLY, enabled=True)  # noqa: E501

    # 1. Reconciled debt token with 5 accrued interest (derived=100, I_obs/I_last=1.05, obs=105)
    event_id = add_balance_bucket(
        database=database,
        address=TEST_ADDR1,
        amount='100',
        ts=now - 3_600,
        asset=debt_token,
    )
    with database.conn.read_ctx() as cursor:
        tx_hash = cursor.execute(
            'SELECT tx_ref FROM chain_events_info WHERE identifier = ?',
            (event_id,),
        ).fetchone()[0]
    with database.user_write() as write_cursor:
        dbevmtx = DBEvmTx(database)
        dbevmtx.add_transactions(
            write_cursor=write_cursor,
            evm_transactions=[EvmTransaction(
                tx_hash=tx_hash,
                chain_id=ChainID.ETHEREUM,
                timestamp=Timestamp(now - 3_600),
                block_number=20_000_000,
                from_address=TEST_ADDR1,
                to_address=debt_token.evm_address,
                value=0,
                gas=100_000,
                gas_price=1,
                gas_used=50_000,
                input_data=b'',
                nonce=1,
            )],
            relevant_address=TEST_ADDR1,
        )
        dbevmtx.add_or_ignore_receipt_data(
            write_cursor=write_cursor,
            chain_id=ChainID.ETHEREUM,
            data={
                'transactionHash': '0x' + tx_hash.hex(),
                'contractAddress': None,
                'status': 1,
                'type': '0x2',
                'logs': [{
                    'logIndex': 0,
                    'address': debt_token.evm_address,
                    'topics': [
                        '0x' + MINT.hex(),
                        '0x' + (b'\x00' * 12 + to_canonical_address(TEST_ADDR2)).hex(),
                        '0x' + (b'\x00' * 12 + to_canonical_address(TEST_ADDR1)).hex(),
                    ],
                    'data': '0x' + (
                        (100 * 10**6).to_bytes(32) +
                        (0).to_bytes(32) +
                        ray.to_bytes(32)
                    ).hex(),
                }],
            },
        )
        # Mark the tx as decoded so history_pending_decoding does not fire
        tx_db_id = write_cursor.execute(
            'SELECT identifier FROM evm_transactions WHERE tx_hash = ?',
            (tx_hash,),
        ).fetchone()[0]
        write_cursor.execute(
            'INSERT OR IGNORE INTO evm_tx_mappings(tx_id, value) VALUES (?, 0)',
            (tx_db_id,),
        )

    add_complete_sync(database, TEST_ADDR1, now)
    add_observation(database, TEST_ADDR1, debt_token, '105', now - 180, observation_index=None)
    result = _report(rotkehlchen_api_server)
    assert BucketReason.INTEREST_INDEX_MISSING in result['pending_reasons']
    assert result['recovery'] == [{
        'chain': 'eth', 'decode': False, 'refresh': True, 'detect_addresses': [],
    }]

    add_observation(
        database=database,
        address=TEST_ADDR1,
        asset=debt_token,
        amount='105',
        observed_at=now - 120,
        observation_index=int(ray * 105 // 100),
    )

    assert _report(rotkehlchen_api_server)['recovery'] == []

    # 2. Pending bucket missing observation_index
    add_balance_bucket(
        database=database,
        address=TEST_ADDR1,
        amount='50',
        ts=now - 3_600,
        asset=atoken_missing_idx,
    )
    add_observation(
        database=database,
        address=TEST_ADDR1,
        asset=atoken_missing_idx,
        amount='52',
        observed_at=now - 120,
        observation_index=None,
    )

    # 3. Pending bucket with observation_index but missing receipt log (I_last unavailable)
    add_balance_bucket(
        database=database,
        address=TEST_ADDR1,
        amount='75',
        ts=now - 3_600,
        asset=atoken_missing_anchor,
    )
    add_observation(
        database=database,
        address=TEST_ADDR1,
        asset=atoken_missing_anchor,
        amount='76',
        observed_at=now - 120,
        observation_index=int(ray * 102 // 100),
    )

    # Run detector (only debt_token is eligible -> reconciled)
    compared = CurrentBalanceMismatchDetector(database=database).run()
    assert compared == 1

    account = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )['accounts'][0]

    reconciled_debt = _bucket(account, debt_token.identifier)
    assert reconciled_debt['status'] == BucketStatus.RECONCILED
    assert reconciled_debt['reasons'] == []
    assert reconciled_debt['check']['derived_balance'] == '100'
    assert reconciled_debt['check']['accrued_interest'] == '5'
    assert reconciled_debt['check']['observed_balance'] == '105'
    assert reconciled_debt['check']['delta'] == '0'

    missing_idx_bucket = _bucket(account, atoken_missing_idx.identifier)
    assert missing_idx_bucket['status'] == BucketStatus.PENDING
    assert BucketReason.INTEREST_INDEX_MISSING in missing_idx_bucket['reasons']
    assert missing_idx_bucket['accrues_interest'] is True
    assert missing_idx_bucket['check'] is None

    missing_anchor_bucket = _bucket(account, atoken_missing_anchor.identifier)
    assert missing_anchor_bucket['status'] == BucketStatus.PENDING
    assert BucketReason.INTEREST_ANCHOR_UNAVAILABLE in missing_anchor_bucket['reasons']
    assert missing_anchor_bucket['check'] is None

    # 4. Now simulate missing borrow (observed=155 -> unexplained delta=50, accrued_interest=5)
    add_observation(
        database=database,
        address=TEST_ADDR1,
        asset=debt_token,
        amount='155',
        observed_at=now - 60,
        observation_index=int(ray * 105 // 100),
    )
    assert CurrentBalanceMismatchDetector(database=database).run() == 1

    account_after = _report(
        rotkehlchen_api_server,
        location=LOCATION_ETHEREUM,
        location_label=TEST_ADDR1,
    )['accounts'][0]
    mismatch_debt = _bucket(account_after, debt_token.identifier)
    assert mismatch_debt['status'] == BucketStatus.MISMATCH
    assert mismatch_debt['check']['derived_balance'] == '100'
    assert mismatch_debt['check']['accrued_interest'] == '5'
    assert mismatch_debt['check']['observed_balance'] == '155'
    assert mismatch_debt['check']['delta'] == '50'
    assert mismatch_debt['issue_id'] is not None
