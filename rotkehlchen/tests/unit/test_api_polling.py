from unittest.mock import Mock, call

import pytest

from rotkehlchen.tests.utils import api


@pytest.fixture(name='polling')
def fixture_polling(monkeypatch: pytest.MonkeyPatch) -> tuple[Mock, Mock]:
    """Advance the clock only when the polling helper sleeps."""
    clock = Mock()
    clock.monotonic.return_value = 0.0

    def advance(seconds: float) -> None:
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(api, 'time', clock)
    monkeypatch.setattr(api, 'api_url_for', Mock(return_value='tasks'))
    monkeypatch.setattr(api, 'requests', requests := Mock())
    return requests.get, clock.sleep


def test_single_task_backoff(polling: tuple[Mock, Mock]) -> None:
    get, sleep = polling
    get.return_value.json.side_effect = [{'result': {'status': 'pending'}}] * 7 + [
        {'result': {'status': 'completed', 'outcome': {'result': 42}, 'status_code': 200}},
    ]
    assert api.wait_for_async_task(Mock(), 5) == {'result': 42, 'status_code': 200}
    assert get.call_count == 8
    assert sleep.call_args_list == [
        call(0.01), call(0.02), call(0.04), call(0.08), call(0.16), call(0.25), call(0.25),
    ]


def test_wait_for_all_tasks(polling: tuple[Mock, Mock]) -> None:
    get, sleep = polling
    headers = {'X-Client-ID': 'client'}
    get.return_value.json.side_effect = [
        {'result': {'completed': [2]}},
        {'result': {'completed': [1, 2]}},
    ]
    api.wait_for_async_tasks(Mock(), [1, 2], headers=headers)
    assert get.call_args_list == [call('tasks', headers=headers)] * 2
    sleep.assert_called_once_with(0.01)


@pytest.mark.parametrize('multiple', [True, False])
def test_polling_respects_deadline(polling: tuple[Mock, Mock], multiple: bool) -> None:
    get, sleep = polling
    server = Mock()
    server.rest_api.rotkehlchen.api_tasks = []
    get.return_value.json.return_value = {'result': {'status': 'pending', 'completed': []}}
    if multiple:
        with pytest.raises(AssertionError, match=r'Timed out waiting for task ids \[5\]'):
            api.wait_for_async_tasks(server, [5], timeout=0.005)
    else:
        with pytest.raises(AssertionError, match='Timed out waiting for task id 5\nTracked task: not tracked'):  # noqa: E501
            api.wait_for_async_task(server, 5, timeout=0.005)

    get.assert_called_once()
    sleep.assert_called_once_with(0.005)


def test_missing_task_fails_immediately(polling: tuple[Mock, Mock]) -> None:
    get, sleep = polling
    get.return_value.json.return_value = {'result': {'status': 'not-found'}}
    with pytest.raises(AssertionError, match='task id 5 but it is not found'):
        api.wait_for_async_task(Mock(), 5)

    get.assert_called_once()
    sleep.assert_not_called()
