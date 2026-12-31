from collections import deque
from copy import deepcopy, replace
from typing import TYPE_CHECKING, Final, NamedTuple

from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_state import BucketKey, BucketRunState, BucketStop
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.tests.utils.factories import make_ethereum_event
from rotkehlchen.types import TimestampMS

if TYPE_CHECKING:
    from collections.abc import Iterator

    from rotkehlchen.history.events.structures.evm_event import EvmEvent

_BUCKETS: Final = ('a', 'b')


class _Bucket(NamedTuple):
    waiting_for: int | None = None
    reported: bool = False
    stop: BucketStop | None = None


def _key(bucket: str) -> BucketKey:
    return 'l', bucket, '', 'ETH'


def _fork(state: BucketRunState[str], events: dict[int, EvmEvent]) -> BucketRunState[str]:
    """Isolate mutations between branches while keeping the original event identities."""
    return deepcopy(state, {id(event): event for event in events.values()})


def _transitions(
        state: BucketRunState[str],
        bucket: str,
        model: _Bucket,
        events: dict[int, EvmEvent],
        trace: tuple[str, ...],
) -> Iterator[tuple[str, _Bucket, BucketRunState[str]]]:
    if model.waiting_for is not None:
        branch = _fork(state, events)
        reported = branch.report_failure_once(bucket)
        assert reported is (not model.reported), (*trace, f'{bucket}: fail')
        yield 'fail', model._replace(reported=True), branch

        branch = _fork(state, events)
        branch.reconcile(bucket)
        yield 'reconcile', _Bucket(), branch

    for identifier, event in events.items():
        before, deficit = FVal(2 - identifier), FVal(-identifier)
        stop = BucketStop(
            identifier, event.timestamp, before, deficit, event.group_identifier,
            IssueKind.NEGATIVE_BALANCE,
        )
        branch = _fork(state, events)
        branch.record_stop(bucket, event, before, deficit)
        yield f'stop {identifier}', model._replace(stop=stop), branch

        if model.waiting_for is None:
            branch = _fork(state, events)
            branch.await_reconciliation(bucket, event, before, deficit)
            yield f'wait {identifier}', _Bucket(
                waiting_for=identifier,
                stop=replace(stop, issue_kind=IssueKind.REBASING_TOKEN),
            ), branch


def _check_state(
        state: BucketRunState[str],
        models: tuple[_Bucket, _Bucket],
        events: dict[int, EvmEvent],
        trace: tuple[str, ...],
) -> None:
    assert state.stops == {
        _key(bucket): model.stop for bucket, model in zip(_BUCKETS, models, strict=True)
        if model.stop is not None
    }, trace
    for bucket, model in zip(_BUCKETS, models, strict=True):
        event = None if model.waiting_for is None else events[model.waiting_for]
        assert state.is_awaiting_reconciliation(bucket) is (event is not None), trace
        assert state.negative_event(bucket) is event, trace

        # Reporting mutates the state. Probe each bucket independently, starting a new
        # wait when necessary to detect a stale report left behind by reconciliation.
        if event is not None:
            assert _fork(state, events).report_failure_once(bucket) is (not model.reported), (
                trace, bucket,
            )
            continue

        for identifier, new_event in events.items():
            probe = _fork(state, events)
            probe.await_reconciliation(bucket, new_event, FVal(1), FVal(-1))
            path = (*trace, f'{bucket}: wait {identifier}')
            assert probe.is_awaiting_reconciliation(bucket), path
            assert probe.negative_event(bucket) is new_event, path
            assert probe.stops[_key(bucket)].event_identifier == identifier, path
            assert probe.report_failure_once(bucket) is True, path


def test_bucket_run_state_transitions() -> None:
    """Explore the reachable states of two independent buckets with two distinct events.

    A plain stop can replace the stop without changing the pending event. Each wait
    allows one failure report. Only reconciliation resets all three together.
    Check every edge before merging equivalent histories, including cycles back to idle.
    """
    events = {
        i: make_ethereum_event(index=i, tx_ref=bytes([i]) * 32, timestamp=TimestampMS(i * 100))
        for i in (1, 2)
    }
    start = (_Bucket(), _Bucket())
    queue: deque[tuple[tuple[_Bucket, _Bucket], BucketRunState[str], tuple[str, ...]]] = deque()
    queue.append((start, BucketRunState(_key), ()))
    seen = {start}
    transitions = 0
    while queue:
        models, state, trace = queue.popleft()
        for i, bucket in enumerate(_BUCKETS):
            for action, updated, branch in _transitions(state, bucket, models[i], events, trace):
                transitions += 1
                path = (*trace, f'{bucket}: {action}')
                target = (updated, models[1]) if i == 0 else (models[0], updated)
                _check_state(branch, target, events, path)
                if target not in seen:
                    seen.add(target)
                    queue.append((target, branch, path))

    # Per bucket: idle, two plain stops, or two waits x three stops x two report states.
    assert len(seen) == 15 ** 2
    assert transitions == len(seen) * len(_BUCKETS) * 4
