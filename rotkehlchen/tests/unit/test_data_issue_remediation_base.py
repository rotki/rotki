from __future__ import annotations

import logging
import threading
from functools import partial
from time import monotonic, sleep
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest

from rotkehlchen.concurrency import Task, TaskCancelledError, cancellable_sleep, current_token
from rotkehlchen.constants import ONE
from rotkehlchen.constants.assets import A_ETH
from rotkehlchen.db.history_events import DBHistoryEvents
from rotkehlchen.errors.cause import FailureCause
from rotkehlchen.errors.misc import InputError, RemoteError
from rotkehlchen.errors.serialization import DeserializationError
from rotkehlchen.history.data_issues.constants import IssueKind, IssueState
from rotkehlchen.history.data_issues.manager import DataIssuesManager
from rotkehlchen.history.data_issues.remediation.base import (
    BaseRemediationStrategy,
    RemediationOutcome,
    RemediationPipeline,
    RemediationWorkerStuckError,
)
from rotkehlchen.history.events.structures.base import HistoryEvent
from rotkehlchen.history.events.structures.types import HistoryEventSubType, HistoryEventType
from rotkehlchen.locations.constants import LOCATION_ETHEREUM
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from collections.abc import Callable

    from rotkehlchen.chain.ethereum.decoding.decoder import EthereumTransactionDecoder
    from rotkehlchen.db.dbhandler import DBHandler
    from rotkehlchen.history.data_issues.types import DataIssue

pytestmark = [
    pytest.mark.accounting_update,
    pytest.mark.parametrize('use_clean_caching_directory', [True]),
]


class StubStrategy(BaseRemediationStrategy):
    def __init__(
            self,
            name: str,
            outcome: RemediationOutcome,
            calls: list[str],
            timeout: float = 30,
            applicable: bool = True,
    ) -> None:
        self.name = name
        self.outcome = outcome
        self.calls = calls
        self.timeout = timeout
        self.applicable = applicable

    def applies_to(self, issue: DataIssue) -> bool:
        return self.applicable and issue.kind == IssueKind.NEGATIVE_BALANCE

    def attempt(self, issue: DataIssue) -> RemediationOutcome:
        self.calls.append(self.name)
        return self.outcome


class BlockingStrategy(StubStrategy):
    def attempt(self, issue: DataIssue) -> RemediationOutcome:
        self.calls.append(self.name)
        cancellable_sleep(10)
        return self.outcome


class FailingStrategy(StubStrategy):
    def attempt(self, issue: DataIssue) -> RemediationOutcome:
        self.calls.append(self.name)
        raise RuntimeError('strategy failed unexpectedly')


class CompletingOnCancellationStrategy(StubStrategy):
    def attempt(self, issue: DataIssue) -> RemediationOutcome:
        assert (token := current_token()) is not None
        deadline = monotonic() + 5
        while token.cancelled is False:
            assert monotonic() < deadline, 'Pipeline did not request cancellation'
            sleep(0.001)
        return self.outcome


class StuckStrategy(StubStrategy):
    """Blocks on an event, which unlike cancellable_sleep never observes cancellation."""

    def __init__(
            self,
            name: str,
            outcome: RemediationOutcome,
            calls: list[str],
            release: threading.Event,
            timeout: float = 30,
    ) -> None:
        super().__init__(name, outcome, calls, timeout=timeout)
        self.release = release

    def attempt(self, issue: DataIssue) -> RemediationOutcome:
        self.calls.append(self.name)
        self.release.wait(10)
        return self.outcome


def test_pipeline_records_completion_when_work_finishes_after_timeout(database: DBHandler) -> None:
    """A worker finishing its commit after cancellation must retain its actual outcome."""
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    RemediationPipeline(manager, (
        CompletingOnCancellationStrategy(
            'committing', RemediationOutcome(True, 'system', 'Committed'), [], timeout=0.01,
        ),
    )).run(issue)

    issue = manager.get_issue(issue.id)
    assert issue.state == IssueState.RESOLVED
    assert len(issue.auto_remediation_attempts) == 1
    assert issue.auto_remediation_attempts[0]['success'] is True
    assert issue.auto_remediation_attempts[0]['attribution'] == 'system'


def _make_issue(database: DBHandler) -> DataIssue:
    with database.user_write() as write_cursor:
        event_id = DBHistoryEvents(database).add_history_event(
            write_cursor=write_cursor,
            event=HistoryEvent(
                group_identifier='remediation-base-event',
                sequence_index=0,
                timestamp=TimestampMS(1),
                location=LOCATION_ETHEREUM,
                location_label='0xaccount',
                asset=A_ETH,
                amount=ONE,
                event_type=HistoryEventType.SPEND,
                event_subtype=HistoryEventSubType.NONE,
            ),
        )
    assert event_id is not None
    manager = DataIssuesManager(database)
    issue_id = manager.write_issue(
        kind=IssueKind.NEGATIVE_BALANCE,
        location=LOCATION_ETHEREUM,
        location_label='0xaccount',
        protocol=None,
        asset='ETH',
        payload={
            'event_identifier': event_id,
            'in_memory_negative_amount': '-1',
            'derived_balance_before_event': '0',
        },
        ts_start=1,
        ts_end=1,
    )
    return manager.get_issue(issue_id)


def test_pipeline_runs_strategies_in_order_until_success(database: DBHandler) -> None:
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    RemediationPipeline(manager, (
        StubStrategy('first', RemediationOutcome(False, 'first_failed', ''), calls),
        StubStrategy('second', RemediationOutcome(True, 'second_succeeded', ''), calls),
    )).run(issue)

    issue = manager.get_issue(issue.id)
    assert calls == ['first', 'second']
    assert issue.state == IssueState.RESOLVED
    assert [attempt['strategy'] for attempt in issue.auto_remediation_attempts] == [
        'first',
        'second',
    ]
    assert issue.payload['resolution'] == {
        'attribution': 'second_succeeded',
        'notes': '',
        'strategy': 'second',
    }


def test_pipeline_cancels_strategy_when_its_budget_expires(database: DBHandler) -> None:
    """A worker that stops cooperatively records a timeout and lets the fallback run."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    started_at = monotonic()
    RemediationPipeline(manager, (
        BlockingStrategy('slow', RemediationOutcome(True, 'too_late', ''), calls, timeout=0.1),
        StubStrategy('fallback', RemediationOutcome(True, 'fallback_succeeded', ''), calls),
    )).run(issue)

    issue = manager.get_issue(issue.id)
    assert monotonic() - started_at < 1
    assert calls == ['slow', 'fallback']
    assert issue.state == IssueState.RESOLVED
    assert issue.auto_remediation_attempts[0]['attribution'] == 'timeout'


def test_pipeline_fails_when_worker_outlives_the_cancellation_grace(
        database: DBHandler,
        caplog: pytest.LogCaptureFixture,
) -> None:
    """A worker blocked in non-cancellable I/O must end the run, not hang it forever."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    release = threading.Event()
    caplog.set_level(logging.ERROR, logger='rotkehlchen.history.data_issues.remediation.base')

    with (
        patch(
            'rotkehlchen.history.data_issues.remediation.base.CANCELLATION_GRACE_PERIOD',
            0.05,
        ),
        pytest.raises(RemediationWorkerStuckError, match='stuck'),
    ):
        RemediationPipeline(manager, (
            StuckStrategy(
                'stuck',
                RemediationOutcome(True, 'system', ''),
                calls,
                release=release,
                timeout=0.2,
            ),
            StubStrategy('fallback', RemediationOutcome(True, 'system', ''), calls),
        )).run(issue)

    try:
        assert calls == ['stuck']
        issue = manager.get_issue(issue.id)
        assert issue.state == IssueState.OPEN
        assert issue.auto_remediation_attempts == []
        messages = [
            record.getMessage() for record in caplog.records
            if record.levelno == logging.ERROR
        ]
        assert any('stuck' in message and 'grace period' in message for message in messages)
    finally:
        release.set()


def test_pipeline_marks_issue_unresolved_when_strategy_fails(database: DBHandler) -> None:
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)

    with pytest.raises(RuntimeError, match='strategy failed unexpectedly'):
        RemediationPipeline(manager, (
            FailingStrategy('failing', RemediationOutcome(False, 'failed', ''), calls),
        )).run(issue)

    assert calls == ['failing']
    assert manager.get_issue(issue.id).state == IssueState.UNRESOLVED


def test_pipeline_records_every_exhausted_attempt(
        database: DBHandler,
        caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    caplog.set_level(logging.DEBUG, logger='rotkehlchen.history.data_issues.remediation.base')

    RemediationPipeline(manager, (
        StubStrategy('first', RemediationOutcome(False, 'system', 'first_failed'), calls),
        StubStrategy('second', RemediationOutcome(False, 'system', 'second_failed'), calls),
    )).run(issue)

    issue = manager.get_issue(issue.id)
    assert calls == ['first', 'second']
    assert issue.state == IssueState.UNRESOLVED
    assert [attempt['strategy'] for attempt in issue.auto_remediation_attempts] == [
        'first',
        'second',
    ]
    logged_strategies = [
        record.message.split("'strategy': ")[1].split(',', maxsplit=1)[0]
        for record in caplog.records
    ]
    assert logged_strategies == [
        "'first'",
        "'second'",
    ]


def test_pipeline_leaves_inapplicable_issue_unchanged(database: DBHandler) -> None:
    calls: list[str] = []
    issue = _make_issue(database)
    strategy = StubStrategy(
        'unused',
        RemediationOutcome(True, 'unused', ''),
        calls,
        applicable=False,
    )

    RemediationPipeline(DataIssuesManager(database), (strategy,)).run(issue)

    assert DataIssuesManager(database).get_issue(issue.id).state == IssueState.OPEN
    assert calls == []


def test_pipeline_restores_open_issue_when_no_attempt_is_recorded(database: DBHandler) -> None:
    """An attempt that finds nothing to do must not consume the issue's open state."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    RemediationPipeline(manager, (
        StubStrategy(
            'nothing_to_do',
            RemediationOutcome(False, 'not_applicable', '', record_attempt=False),
            calls,
        ),
    )).run(issue)

    issue = manager.get_issue(issue.id)
    assert calls == ['nothing_to_do']
    assert issue.state == IssueState.OPEN
    assert issue.auto_remediation_attempts == []


def test_pipeline_persists_successful_attempt_and_resolution_together(
        database: DBHandler,
) -> None:
    """A crash between the attempt and the state must not strand a successful attempt."""
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    with (
        patch.object(manager, 'append_auto_remediation_attempt') as append_attempt,
        patch.object(manager, 'update_state', wraps=manager.update_state) as update_state,
    ):
        RemediationPipeline(manager, (
            StubStrategy('fixes', RemediationOutcome(True, 'system', 'Fixed'), []),
        )).run(issue)

    append_attempt.assert_not_called()
    assert (resolving := update_state.call_args_list[-1].kwargs)['state'] == IssueState.RESOLVED
    assert resolving['attempt']['success'] is True
    assert resolving['resolution']['strategy'] == 'fixes'
    issue = manager.get_issue(issue.id)
    assert issue.state == IssueState.RESOLVED
    assert [attempt['strategy'] for attempt in issue.auto_remediation_attempts] == ['fixes']


@pytest.mark.parametrize('error_factory', [
    lambda: RemoteError('receipt unavailable', cause=FailureCause.NETWORK),
    lambda: DeserializationError('receipt unavailable'),
    lambda: InputError('receipt unavailable'),
])
@pytest.mark.parametrize('fallback', [False, True])
def test_pipeline_records_operational_failure_and_continues(
        database: DBHandler,
        error_factory: Callable[[], Exception],
        fallback: bool,
) -> None:
    """Record operational errors and either run the fallback or leave the issue unresolved."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    failing = StubStrategy('failing', RemediationOutcome(False, 'system', ''), calls)
    strategies: tuple[BaseRemediationStrategy, ...] = (failing,)
    if fallback:
        strategies += (StubStrategy('fallback', RemediationOutcome(True, 'system', ''), calls),)

    with patch.object(failing, 'attempt', side_effect=error_factory()):
        RemediationPipeline(manager, strategies).run(issue)

    issue = manager.get_issue(issue.id)
    assert issue.state == (IssueState.RESOLVED if fallback else IssueState.UNRESOLVED)
    assert calls == (['fallback'] if fallback else [])
    assert len(issue.auto_remediation_attempts) == (2 if fallback else 1)
    attempt = issue.auto_remediation_attempts[0]
    assert attempt['strategy'] == 'failing'
    assert attempt['success'] is False
    assert attempt['attribution'] == 'strategy_failed'
    assert attempt['reason'] == 'receipt unavailable'


def test_pipeline_propagates_cancellation_without_running_fallback(database: DBHandler) -> None:
    """Propagate cancellation without running the fallback, leaving the issue retryable."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    cancelled = StubStrategy('cancelled', RemediationOutcome(False, 'system', ''), calls)
    with (
        patch.object(cancelled, 'attempt', side_effect=TaskCancelledError('cancelled')),
        pytest.raises(TaskCancelledError),
    ):
        RemediationPipeline(manager, (
            cancelled,
            StubStrategy('fallback', RemediationOutcome(True, 'system', ''), calls),
        )).run(issue)

    assert calls == []
    issue = manager.get_issue(issue.id)
    assert issue.state == IssueState.OPEN
    assert issue.auto_remediation_attempts == []


@pytest.mark.parametrize('preview', [False, True])
def test_pipeline_timeout_cancels_decoder_lock_wait(
        database: DBHandler,
        ethereum_transaction_decoder: EthereumTransactionDecoder,
        preview: bool,
) -> None:
    """A busy decoder must yield to the timeout without releasing another worker's lock."""
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    strategy = StubStrategy('busy', RemediationOutcome(False, 'system', ''), calls, timeout=0.02)
    decoder = ethereum_transaction_decoder
    decode = (
        partial(
            decoder.decode_transaction_without_persistence, transaction=Mock(), tx_receipt=Mock(),
        )
        if preview else partial(decoder.decode_transaction_hashes, ignore_cache=True, tx_hashes=[])
    )
    pipeline = RemediationPipeline(manager, (
        strategy,
        StubStrategy('fallback', RemediationOutcome(True, 'system', ''), calls),
    ))
    with patch.object(strategy, 'attempt', side_effect=lambda issue: decode()):
        decoder.undecoded_tx_query_lock.acquire()
        task = Task(
            name='test remediation lock timeout', target=pipeline.run, args=(issue,),
        ).start()
        try:
            task.join(timeout=1)
            assert task.dead, 'Remediation kept waiting for the decoder lock after timeout'
            task.get()
            assert decoder.undecoded_tx_query_lock.acquire(blocking=False) is False
        finally:
            decoder.undecoded_tx_query_lock.release()
            task.join(timeout=5)

    assert calls == ['fallback']
    issue = manager.get_issue(issue.id)
    assert issue.state == IssueState.RESOLVED
    assert issue.auto_remediation_attempts[0]['attribution'] == 'timeout'
    assert decoder.undecoded_tx_query_lock.acquire(blocking=False)
    decoder.undecoded_tx_query_lock.release()


def _dismiss(manager: DataIssuesManager, issue_id: int) -> None:
    manager.dismiss(issue_id)


def _delete(manager: DataIssuesManager, issue_id: int) -> None:
    with manager.db.user_write() as write_cursor:
        write_cursor.execute('DELETE FROM data_issues WHERE id = ?', (issue_id,))


@pytest.mark.parametrize('resolved', [False, True])
@pytest.mark.parametrize('change', [_dismiss, _delete])
def test_pipeline_skips_issue_changed_while_a_strategy_runs(
        database: DBHandler,
        change: Callable[[DataIssuesManager, int], None],
        resolved: bool,
) -> None:
    """A user dismissing or deleting the issue mid-attempt must not abort the run.

    The changed issue is left exactly as the user left it: no attempt or resolution of
    the interrupted strategy is written to it.
    """
    calls: list[str] = []
    manager = DataIssuesManager(database)
    issue = _make_issue(database)
    changing = StubStrategy('changing', RemediationOutcome(resolved, 'system', ''), calls)

    def change_then_finish(issue: DataIssue) -> RemediationOutcome:
        change(manager, issue.id)
        return changing.outcome

    with patch.object(changing, 'attempt', side_effect=change_then_finish):
        RemediationPipeline(manager, (
            changing,
            StubStrategy('fallback', RemediationOutcome(True, 'system', ''), calls),
        )).run(issue)

    assert calls == []
    if change is _dismiss:
        dismissed = manager.get_issue(issue.id)
        assert dismissed.state == IssueState.DISMISSED
        assert dismissed.auto_remediation_attempts == issue.auto_remediation_attempts
        assert dismissed.payload == issue.payload
    else:
        assert manager.list_issues() == []
