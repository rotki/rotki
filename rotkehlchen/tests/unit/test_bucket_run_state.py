from copy import deepcopy, replace
from itertools import product
from typing import Final, NamedTuple

from rotkehlchen.fval import FVal
from rotkehlchen.history.data_issues.bucket_state import BucketKey, BucketRunState, BucketStop
from rotkehlchen.history.data_issues.constants import IssueKind
from rotkehlchen.tests.utils.factories import make_ethereum_event
from rotkehlchen.types import TimestampMS

_INPUTS: Final = {
    i: (
        make_ethereum_event(index=i, tx_ref=bytes([i]) * 32, timestamp=TimestampMS(i * 100)),
        FVal(2 - i), FVal(-i),
    ) for i in (1, 2)
}
_STOPS: Final = {
    i: BucketStop(
        i, event.timestamp, before, deficit, event.group_identifier, IssueKind.NEGATIVE_BALANCE,
    )
    for i, (event, before, deficit) in _INPUTS.items()
}
_WAITS: Final = {
    i: replace(stop, issue_kind=IssueKind.REBASING_TOKEN) for i, stop in _STOPS.items()
}


class _Bucket(NamedTuple):
    waiting: int | None = None
    reported: bool = False
    plain_stop: int | None = None


def _key(name: str) -> BucketKey:
    return 'l', name, '', 'ETH'


def _start(models: dict[str, _Bucket]) -> BucketRunState[str]:
    """A plain stop can overwrite a pending stop without changing the wait or notification."""
    state = BucketRunState[str](_key)
    for name, model in models.items():
        if (i := model.waiting) is not None:
            state.await_reconciliation(name, *_INPUTS[i])
            if model.reported:
                assert state.report_failure_once(name)
        if (i := model.plain_stop) is not None:
            state.record_stop(name, *_INPUTS[i])
    return state


def test_bucket_run_state_transitions() -> None:
    """Run all four legal actions from each state in the two-bucket model."""
    models = [
        _Bucket(waiting, reported, stop)
        for waiting, reported, stop in product([None, *_INPUTS], (False, True), [None, *_INPUTS])
        if waiting is not None or not reported
    ]
    event_refs = {id(event): event for event, _, _ in _INPUTS.values()}
    edges = 0
    for left, right, target in product(models, models, ('a', 'b')):
        initial = {'a': left, 'b': right}
        before = initial[target]
        actions: list[tuple[str, int | None]] = [('stop', i) for i in _INPUTS]
        if before.waiting is None:
            actions.extend(('wait', i) for i in _INPUTS)
        else:
            actions.extend([('fail', None), ('reconcile', None)])

        for action, i in actions:
            state = _start(initial)
            trace = (initial, target, action, i)
            if action == 'fail':
                assert state.report_failure_once(target) is (not before.reported), trace
                after = before._replace(reported=True)
            elif action == 'reconcile':
                state.reconcile(target)
                after = _Bucket()
            elif action == 'wait':
                assert i is not None
                state.await_reconciliation(target, *_INPUTS[i])
                after = _Bucket(waiting=i)
            else:
                assert i is not None
                state.record_stop(target, *_INPUTS[i])
                after = before._replace(plain_stop=i)

            final = {**initial, target: after}
            expected = {}
            for name, model in final.items():
                event = _INPUTS[model.waiting][0] if model.waiting is not None else None
                assert state.is_awaiting_reconciliation(name) is (event is not None), trace
                assert state.negative_event(name) is event, trace
                if model.plain_stop is not None:
                    expected[_key(name)] = _STOPS[model.plain_stop]
                elif model.waiting is not None:
                    expected[_key(name)] = _WAITS[model.waiting]
            assert state.stops == expected, trace

            # Probe the actual successor before reconstructing another history.
            # Even a plain stop could have left a stale notification behind.
            for name, model in final.items():
                if model.waiting is not None:
                    probe = deepcopy(state, event_refs.copy())
                    assert probe.report_failure_once(name) is (not model.reported), trace
                    continue
                for idx, args in _INPUTS.items():
                    probe = deepcopy(state, event_refs.copy())
                    probe.await_reconciliation(name, *args)
                    assert probe.is_awaiting_reconciliation(name), trace
                    assert probe.negative_event(name) is args[0], trace
                    assert probe.stops == {**expected, _key(name): _WAITS[idx]}, trace
                    assert probe.report_failure_once(name) is True, trace
            edges += 1
    assert edges == 1800
