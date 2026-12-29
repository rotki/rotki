import threading
from concurrent.futures import Future
from typing import TYPE_CHECKING
from unittest.mock import MagicMock, patch

import pytest

from rotkehlchen.assets.asset import Asset
from rotkehlchen.balances.historical import HistoricalBalancesManager, _TrackedBalanceEvent
from rotkehlchen.chain.evm.types import NodeName, WeightedNode, string_to_evm_address
from rotkehlchen.chain.mixins.rpc_nodes import RPCNode
from rotkehlchen.concurrency import TaskCancelledError, spawn
from rotkehlchen.constants import ONE
from rotkehlchen.db.cache import DBCacheStatic, mark_stale_from_ts
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.detectors.current_balance import run_current_balance_detection
from rotkehlchen.history.data_issues.diagnostics import get_processing_state
from rotkehlchen.history.data_issues.observations import (
    ObservationSource,
    record_wallet_observations,
)
from rotkehlchen.history.events.structures.types import HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM, LOCATION_OPTIMISM
from rotkehlchen.tasks.balance_investigations import BalanceInvestigations
from rotkehlchen.tasks.historical_balances import _flush_metrics_batch, process_historical_balances
from rotkehlchen.tests.unit.test_data_issues import _add_history_event
from rotkehlchen.tests.unit.test_evm_indexer_order import DummyEvmNodeInquirer
from rotkehlchen.tests.utils.reconciliation import track_blockchain_account
from rotkehlchen.types import ChainID, SupportedBlockchain, Timestamp, TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.locations.types import LocationIdentifier
    from rotkehlchen.tasks.manager import TaskManager


@pytest.fixture(name='checks')
def fixture_checks(database: DBHandler) -> Iterator[BalanceInvestigations]:
    with database.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name IN (?, ?)', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
            DBCacheStatic.PENDING_DETECTION_FROM_TS.value,
        ))
        database.set_static_cache(
            cursor, DBCacheStatic.LAST_HISTORICAL_BALANCE_PROCESSING_TS, Timestamp(42),
        )
    with patch('rotkehlchen.inquirer.Inquirer.get_cached_current_price_entry', return_value=None):
        yield BalanceInvestigations(database, MagicMock())


def _add(
        checks: BalanceInvestigations,
        index: int,
        location: LocationIdentifier = LOCATION_ETHEREUM,
) -> int:
    address = f'0x{index:040}'
    chain = (
        SupportedBlockchain.ETHEREUM if location == LOCATION_ETHEREUM
        else SupportedBlockchain.OPTIMISM
    )
    with checks.db.user_write() as cursor:
        cursor.execute(
            'INSERT INTO blockchain_accounts(blockchain, account) VALUES (?, ?)',
            (chain.value, address),
        )
    return checks.manager.write_issue(
        kind=IssueKind.CURRENT_BALANCE_MISMATCH,
        location=location,
        location_label=address,
        asset='ETH',
        protocol=None,
        payload={'derived_balance': '1', 'observed_balance': '2', 'delta': '1',
                 'queried_at_ts': 2, 'latest_event_identifier': None},
        ts_start=1000, ts_end=2000,
    )


def test_discovery_and_cooldown() -> None:
    node = DummyEvmNodeInquirer()
    regular, archive = [
        NodeName(name=name, endpoint=name, owned=False, blockchain=SupportedBlockchain.ETHEREUM)
        for name in ('regular', 'archive')
    ]
    node.rpc_mapping[regular] = RPCNode(MagicMock(), is_archive=False, is_pruned=False)
    candidate = WeightedNode(node_info=archive, active=True, weight=ONE)
    node.task_supervisor = MagicMock()
    with (
        patch.object(node, '_get_configured_nodes', return_value=[candidate]),
        patch.object(node, 'connect_to_multiple_nodes') as connect,
        patch.object(node.task_supervisor, 'has_task', return_value=True) as pending,
    ):
        assert node.ensure_archive_node() is False
        connect.assert_not_called()
        pending.return_value = False
        assert node.ensure_archive_node() is False
        assert node.ensure_archive_node() is False
        connect.assert_called_once_with([candidate])
        node.refresh_nodes(added={archive}, removed=set())
        node.failed_to_connect_nodes.add(archive.name)
        assert not node.ensure_archive_node()
        connect.assert_called_once_with([candidate])
        node.refresh_nodes(added={archive}, removed=set())
        task = MagicMock()
        task.join.side_effect = lambda timeout: node.rpc_mapping.update({
            archive: RPCNode(MagicMock(), is_archive=True, is_pruned=False),
        })
        node.task_supervisor.running_tasks.return_value = [task]
        assert node.ensure_archive_node() is True
        assert connect.call_count == 2
        with patch.object(node, '_get_configured_nodes', return_value=[]):
            assert not node.has_archive_node()  # No longer configured, still connected.
        node.mark_node_rate_limited(archive, '429')
        assert node.get_archive_call_order() == []
        node.refresh_nodes(added=set(), removed={archive})
        assert node.has_archive_node() is False


def test_investigations_limit_after_archive_filter(checks: BalanceInvestigations) -> None:
    eligible = [_add(checks, i) for i in range(1, 13)]
    unavailable = [_add(checks, i, LOCATION_OPTIMISM) for i in range(13, 25)]
    managers = {chain: MagicMock() for chain in (ChainID.OPTIMISM, ChainID.ETHEREUM)}
    managers[ChainID.OPTIMISM].node_inquirer.ensure_archive_node.return_value = False
    with patch.object(checks.chains, 'get_evm_manager', side_effect=managers.__getitem__):
        checks.run(lambda: False)
        checks.run(lambda: False)
    assert all(not checks.manager.get_issue(i).auto_remediation_attempts for i in unavailable)
    for i in eligible:
        issue = checks.manager.get_issue(i)
        assert issue.state == IssueState.OPEN
        if i in eligible[-10:]:
            attempt, = issue.auto_remediation_attempts
            assert attempt['divergence']['status'] == 'no_checkpoints'
            assert attempt['to_timestamp'] == 2
        else:
            assert not issue.auto_remediation_attempts
    assert managers[ChainID.OPTIMISM].node_inquirer.ensure_archive_node.call_count == 2


@pytest.mark.parametrize('change', ['dismiss', 'stale', 'remove', 'refresh', 'logout', 'archive'])
def test_obsolete_probe_is_discarded(checks: BalanceInvestigations, change: str) -> None:
    issue_id = _add(checks, 1)

    original = HistoricalBalancesManager.find_onchain_balance_divergence

    def mutate(*args, **kwargs):
        result = original(*args, **kwargs)
        if change == 'dismiss':
            checks.manager.dismiss(issue_id)
        elif change == 'archive':
            node = checks.chains.get_evm_manager(ChainID.ETHEREUM).node_inquirer
            node.has_archive_node = MagicMock(return_value=False)
        elif change == 'logout':
            checks.chains.premium = None
        else:
            with checks.db.user_write() as cursor:
                if change == 'stale':
                    mark_stale_from_ts(cursor, 0)
                elif change == 'remove':
                    cursor.execute('DELETE FROM blockchain_accounts')
                else:
                    cursor.execute('UPDATE data_issues SET ts_end=3000 WHERE id=?', (issue_id,))
        return result

    with patch.object(
        HistoricalBalancesManager, 'find_onchain_balance_divergence',
        autospec=True, side_effect=mutate,
    ) as probe:
        checks.run(lambda: False)
        probe.assert_called_once()
    assert not checks.manager.get_issue(issue_id).auto_remediation_attempts


def test_manual_check_joins_automatic_search(checks: BalanceInvestigations) -> None:
    issue_id = _add(checks, 1)
    issue = checks.manager.get_issue(issue_id)
    entered, release = threading.Event(), threading.Event()
    original = HistoricalBalancesManager.find_onchain_balance_divergence

    def probe(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    address = string_to_evm_address(issue.location_label)
    original_wait = Future.result

    def wait_for_probe(future, timeout=None):
        release.set()
        return original_wait(future, timeout)

    with patch.object(
        HistoricalBalancesManager, 'find_onchain_balance_divergence',
        autospec=True, side_effect=probe,
    ) as method:
        worker = spawn(checks.run, lambda: False)
        assert entered.wait(5)
        with pytest.raises(InputError, match='Refresh'):
            checks.search_issue(issue_id, ChainID.ETHEREUM, address, Asset('ETH'), Timestamp(1))
        with patch.object(Future, 'result', wait_for_probe):
            manual = spawn(
                checks.search_issue, issue_id, ChainID.ETHEREUM,
                address, Asset('ETH'), Timestamp(2),
            )
            assert release.wait(5)
            worker.join(5)
            manual.join(5)
        assert manual.get().status == 'no_checkpoints'
        method.assert_called_once()
    assert len(checks.manager.get_issue(issue_id).auto_remediation_attempts) == 1


def test_admission(task_manager: TaskManager) -> None:
    with (
        patch.object(task_manager.chains_aggregator, 'premium', None),
        patch.object(task_manager.task_supervisor, 'spawn_and_track') as scheduled,
        patch('rotkehlchen.tasks.manager.processing_revision', return_value='ready'),
    ):
        assert task_manager._maybe_investigate_balances() is None
        task_manager.chains_aggregator.premium = MagicMock()
        with patch.object(task_manager, '_investigation_blocked', return_value=True):
            assert task_manager._maybe_investigate_balances() is None
        scheduled.assert_not_called()
        assert task_manager._maybe_investigate_balances() is not None
        assert task_manager._maybe_investigate_balances() is None
        scheduled.assert_called_once()


def test_stale_evidence_and_refresh(checks: BalanceInvestigations) -> None:
    issue_id = _add(checks, 1)
    checks.run(lambda: False)
    with checks.db.user_write() as cursor:
        mark_stale_from_ts(cursor, 0)
        # Reprocessing can finish in the very same second.
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
        ))
    with checks.db.conn.read_snapshot_ctx() as cursor:
        issue = checks.manager.get_issue(issue_id, cursor)
        checks.hide_stale_results(cursor, (issue,), {})
    attempt, = issue.auto_remediation_attempts
    assert attempt['outcome'] == 'stale'
    assert 'divergence' not in attempt
    checks.run(lambda: False)
    old, new = checks.manager.get_issue(issue_id).auto_remediation_attempts
    assert 'divergence' not in old
    assert new['divergence']['status'] == 'no_checkpoints'


def test_same_second_balance_rebuild(checks: BalanceInvestigations) -> None:
    """A new receipt can replace a saved no-checkpoints result in the same second."""
    database = checks.db
    with patch('rotkehlchen.tasks.historical_balances.ts_now', return_value=Timestamp(42)):
        assert process_historical_balances(database, database.msg_aggregator)
        run_current_balance_detection(database, database.msg_aggregator)
        issue_id = _add(checks, 1)
        checks.run(lambda: False)
        with database.conn.read_snapshot_ctx() as cursor:
            revision = get_processing_state(cursor, database)['revision']
            attempt, = checks.manager.get_issue(issue_id, cursor).auto_remediation_attempts
            assert attempt['divergence']['status'] == 'no_checkpoints'

        receipt = _add_history_event(database, event_type=HistoryEventType.RECEIVE)
        assert process_historical_balances(database, database.msg_aggregator)
        run_current_balance_detection(database, database.msg_aggregator)

    with database.conn.read_snapshot_ctx() as cursor:
        assert cursor.execute(
            'SELECT metric_value FROM event_metrics WHERE event_identifier=? '
            "AND metric_key='balance'",
            (receipt,),
        ).fetchone() == ('1',)
        issue = checks.manager.get_issue(issue_id, cursor)
        checks.hide_stale_results(cursor, (issue,), {})
        attempt, = issue.auto_remediation_attempts
        assert attempt['outcome'] == 'stale'
        assert 'divergence' not in attempt
        assert get_processing_state(cursor, database)['revision'] != revision


def test_failure_retry_and_next_issue(checks: BalanceInvestigations) -> None:
    first, second = _add(checks, 1), _add(checks, 2)
    error = RemoteError('internal RPC error', cause=FailureCause.RATE_LIMITED)
    with patch.object(checks, '_probe', side_effect=error) as probe:
        checks.run(lambda: False)
        checks.run(lambda: False)
        assert probe.call_count == 2
    for issue_id in (first, second):
        attempt, = checks.manager.get_issue(issue_id).auto_remediation_attempts
        assert attempt['success'] is False
        assert 'internal RPC error' not in str(attempt)


def test_larger_cached_value_ranks_first(checks: BalanceInvestigations) -> None:
    first = _add(checks, 1)
    for i in range(2, 12):
        _add(checks, i)
    with checks.db.user_write() as cursor:
        cursor.execute(
            "UPDATE data_issues SET payload_json=json_set(payload_json, '$.delta', '-99') "
            "WHERE id=?", (first,),
        )
    with patch('rotkehlchen.inquirer.Inquirer.get_cached_current_price_entry') as price:
        price.return_value.price = ONE
        checks.run(lambda: False)
    assert checks.manager.get_issue(first).auto_remediation_attempts


@pytest.mark.parametrize('change', ['refresh', 'resolve', 'dismiss', 'pending', 'stale'])
def test_manual_issue_search(checks: BalanceInvestigations, change: str) -> None:
    issue_id = _add(checks, 1)
    checks.run(lambda: False)
    address = string_to_evm_address(checks.manager.get_issue(issue_id).location_label)
    if change == 'resolve':
        checks.manager.resolve_manually(issue_id)
    elif change == 'dismiss':
        checks.manager.dismiss(issue_id)
    else:
        with checks.db.user_write() as cursor:
            if change == 'refresh':
                record_wallet_observations(
                    cursor, SupportedBlockchain.ETHEREUM, address, {'ETH': FVal(2)},
                    Timestamp(12), ObservationSource.BALANCE_QUERY,
                )
            elif change == 'pending':
                checks.db.set_static_cache(cursor, DBCacheStatic.PENDING_DETECTION_FROM_TS, '0')
            else:
                mark_stale_from_ts(cursor, 0)

    with checks.db.conn.read_snapshot_ctx() as cursor:
        issue = checks.manager.get_issue(issue_id, cursor)
        checks.hide_stale_results(cursor, (issue,), {})
    attempt, = issue.auto_remediation_attempts
    if change in ('pending', 'stale'):
        assert attempt['outcome'] == 'stale'
    else:
        assert attempt['divergence']['status'] == 'no_checkpoints'
    assert checks.search_issue(
        issue_id, ChainID.ETHEREUM, address, Asset('ETH'), Timestamp(2),
    ).status == 'no_checkpoints'


def test_constant_discrepancy_through_withdrawal(checks: BalanceInvestigations) -> None:
    issue_id = _add(checks, 1)
    node = checks.chains.get_evm_manager(ChainID.ETHEREUM).node_inquirer
    balances = {1: FVal(1001), 2: FVal(11)}
    events = [
        _TrackedBalanceEvent(i, None, None, Timestamp(i), FVal(amount), i)
        for i, amount in enumerate((1000, 10), start=1)
    ]
    with (
        patch.object(node, 'native_token', Asset('ETH')),
        patch.object(
            node, 'query_archive_balance', side_effect=lambda block_number, **_: balances[block_number],  # noqa: E501
        ),
        patch.object(
            HistoricalBalancesManager, '_get_tracked_wallet_balance_events', return_value=events,
        ),
    ):
        checks.run(lambda: False)
    attempt, = checks.manager.get_issue(issue_id).auto_remediation_attempts
    assert attempt['divergence']['first_diverged']['event_identifier'] == 1
    assert attempt['divergence']['last_matching'] is None
    assert attempt['divergence']['tolerance'] == '0'


def test_cancelled_manual_owner_allows_immediate_retry(checks: BalanceInvestigations) -> None:
    issue_id = _add(checks, 1)
    address = string_to_evm_address(checks.manager.get_issue(issue_id).location_label)
    entered, joined = threading.Event(), threading.Event()
    original_wait = Future.result

    def wait_for_probe(future, timeout=None):
        joined.set()
        return original_wait(future, timeout)

    def cancel(**kwargs):
        entered.set()
        assert joined.wait(5)
        raise TaskCancelledError

    with (
        patch.object(HistoricalBalancesManager, 'find_onchain_balance_divergence', side_effect=cancel),  # noqa: E501
        patch.object(Future, 'result', wait_for_probe),
    ):
        manual = spawn(
            checks.search_issue, issue_id, ChainID.ETHEREUM, address, Asset('ETH'), Timestamp(2),
        )
        assert entered.wait(5)
        checks.run(lambda: False)
        manual.join(5)
    assert joined.is_set()
    assert not checks.manager.get_issue(issue_id).auto_remediation_attempts
    checks.run(lambda: False)
    attempt, = checks.manager.get_issue(issue_id).auto_remediation_attempts
    assert attempt['divergence']['status'] == 'no_checkpoints'


def test_saved_comparisons_share_history_snapshot(checks: BalanceInvestigations) -> None:
    issue_ids = [_add(checks, i) for i in range(1, 4)]
    checks.run(lambda: False)
    with checks.db.conn.read_snapshot_ctx() as cursor:
        issues = [checks.manager.get_issue(issue_id, cursor) for issue_id in issue_ids]
        issues[0].payload['delta'] = '3'
        with patch.object(
            checks.db, 'get_static_caches', wraps=checks.db.get_static_caches,
        ) as read:
            checks.hide_stale_results(cursor, issues, {})
            read.assert_called_once()

    assert issues[0].auto_remediation_attempts[0]['outcome'] == 'stale'
    for issue in issues[1:]:
        assert issue.auto_remediation_attempts[0]['divergence']['status'] == 'no_checkpoints'


def test_manual_search_during_metrics_rebuild(checks: BalanceInvestigations) -> None:
    issue_id = _add(checks, 1)
    address = string_to_evm_address(checks.manager.get_issue(issue_id).location_label)

    def search() -> None:
        checks.search_issue(issue_id, ChainID.ETHEREUM, address, Asset('ETH'), Timestamp(2))

    def rebuild(*args, **kwargs):
        result = original(*args, **kwargs)
        assert _flush_metrics_batch(checks.db, [], None, first_batch_written=False)
        return result

    original = HistoricalBalancesManager.find_onchain_balance_divergence
    with patch.object(
        HistoricalBalancesManager, 'find_onchain_balance_divergence',
        autospec=True, side_effect=rebuild,
    ) as probe:
        with pytest.raises(InputError, match='changed during'):
            search()
        with pytest.raises(InputError, match='unavailable'):
            search()
        probe.assert_called_once()

    assert process_historical_balances(checks.db, checks.db.msg_aggregator, TimestampMS(9000))
    with checks.db.conn.read_ctx() as cursor:
        assert checks.db.get_static_cache(cursor, DBCacheStatic.PENDING_DETECTION_FROM_TS) == 0
    search()


def test_archive_lost_during_batch(checks: BalanceInvestigations) -> None:
    eligible = [_add(checks, i) for i in range(1, 11)]
    for i in range(11, 21):
        _add(checks, i, LOCATION_OPTIMISM)
    managers = {chain: MagicMock() for chain in (ChainID.OPTIMISM, ChainID.ETHEREUM)}
    node = managers[ChainID.OPTIMISM].node_inquirer
    node.has_archive_node.side_effect = [True, False, False]
    with (
        patch.object(checks.chains, 'get_evm_manager', side_effect=managers.__getitem__),
        patch.object(checks, '_probe', wraps=checks._probe) as probe,
    ):
        checks.run(lambda: False)
    assert probe.call_count == 10
    assert not checks.manager.get_issue(eligible[0]).auto_remediation_attempts
    assert all(checks.manager.get_issue(i).auto_remediation_attempts for i in eligible[1:])


def test_investigation_batch_notification(checks: BalanceInvestigations) -> None:
    first, second = _add(checks, 1), _add(checks, 2)
    with patch.object(checks.db.msg_aggregator, 'add_message') as notify:
        checks.run(lambda: False)
        checks.run(lambda: False)
    messages = [call.kwargs['data'] for call in notify.call_args_list]
    assert [(msg['phase'], msg.get('issue_id')) for msg in messages] == [
        ('running', second), ('completed', second),
        ('running', first), ('completed', first),
        ('completed', None),
    ]


@pytest.mark.parametrize('action', ['resolve_manually', 'dismiss'])
def test_closed_shortfall_keeps_stop_comparison(
        checks: BalanceInvestigations,
        action: str,
) -> None:
    track_blockchain_account(checks.db, address := f'0x{1:040}')
    stop_id = _add_history_event(checks.db, ts=1000)
    event_id = _add_history_event(checks.db, group_identifier='shortfall', ts=2000)
    issue_id = checks.manager.write_issue(
        kind=IssueKind.MISSING_COST_BASIS, location=LOCATION_ETHEREUM,
        location_label=address, protocol=None, asset='ETH', ts_start=2000, ts_end=2000,
        payload={
            'event_identifier': event_id, 'group_identifier': 'shortfall',
            'requested_amount': '2', 'covered_amount': '1',
            'uncovered_amount': '1', 'fallback_basis': '0',
        },
    )
    with checks.db.user_write() as cursor:
        cursor.execute('DELETE FROM key_value_cache WHERE name=?', (
            DBCacheStatic.STALE_BALANCES_FROM_TS.value,
        ))
        cursor.execute(
            'INSERT INTO bucket_processing_stops(location, location_label, asset, '
            'event_identifier, event_timestamp, derived_balance_before_event, negative_amount) '
            'VALUES (?, ?, ?, ?, ?, ?, ?)',
            (LOCATION_ETHEREUM, address, 'ETH', stop_id, 1000, '0', '-1'),
        )
    checks.run(lambda: False)
    getattr(checks.manager, action)(issue_id)
    with checks.db.conn.read_snapshot_ctx() as cursor:
        issue = checks.manager.get_issue(issue_id, cursor)
        checks.hide_stale_results(cursor, (issue,), {})
    attempt, = issue.auto_remediation_attempts
    assert attempt['to_timestamp'] == 1
    assert attempt['divergence']['status'] == 'no_checkpoints'

    with checks.db.user_write() as cursor:
        cursor.execute('DELETE FROM bucket_processing_stops')
    with checks.db.conn.read_snapshot_ctx() as cursor:
        checks.hide_stale_results(cursor, (issue,), {})
    assert attempt['outcome'] == 'stale'


@pytest.mark.parametrize('exclusion', ['disabled', 'untracked', 'ignored'])
def test_explicit_search_on_excluded_wallet(checks: BalanceInvestigations, exclusion: str) -> None:
    issue_id = _add(checks, 1)
    address = string_to_evm_address(checks.manager.get_issue(issue_id).location_label)
    if exclusion == 'untracked':
        with checks.db.user_write() as cursor:
            cursor.execute('DELETE FROM blockchain_accounts')
    with (
        patch('rotkehlchen.tasks.balance_investigations.are_queries_disabled',
              return_value=exclusion == 'disabled'),
        patch.object(checks.db, 'get_ignored_asset_ids',
                     return_value={'ETH'} if exclusion == 'ignored' else set()),
    ):
        checks.run(lambda: False)
        assert not checks.manager.get_issue(issue_id).auto_remediation_attempts
        assert checks.search_issue(
            issue_id, ChainID.ETHEREUM, address, Asset('ETH'), Timestamp(2),
        ).status == 'no_checkpoints'


def test_owned_archive_first() -> None:
    node = DummyEvmNodeInquirer()
    public, owned = [
        WeightedNode(node_info=NodeName(
            name=name, endpoint=name, owned=is_owned, blockchain=SupportedBlockchain.ETHEREUM,
        ), active=True, weight=ONE)
        for name, is_owned in (('1RPC', False), ('My Node', True))
    ]
    for entry in (public, owned):
        node.rpc_mapping[entry.node_info] = RPCNode(MagicMock(), is_archive=True, is_pruned=False)
    with patch.object(node, '_get_configured_nodes', return_value=[public, owned]):
        assert node.get_archive_call_order() == [owned, public]
        node.mark_node_rate_limited(owned.node_info, '429')
        assert node.get_archive_call_order() == [public]
