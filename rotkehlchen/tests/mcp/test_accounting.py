import asyncio
import selectors
from http import HTTPStatus
from typing import Any, Final, get_args

import pytest
import requests
from mcp import types
from mcp.shared.memory import create_connected_server_and_client_session

from rotkehlchen.fval import FVal
from rotkehlchen.history.events.structures.eth2 import EthWithdrawalEvent
from rotkehlchen.mcp import accounting, analytics, backend, server
from rotkehlchen.mcp.backend import BackendOutcome, BackendQueryError
from rotkehlchen.mcp.constants import PrivacyMode
from rotkehlchen.mcp.references import (
    UnknownReferenceError,
    get_reference_registry,
    sanitize,
)
from rotkehlchen.tests.utils.ethereum import TEST_ADDR1
from rotkehlchen.types import TimestampMS

USDC = 'eip155:1/erc20:0xA0b86991c6218b36c1d19D4a2e9Eb0cE3606eB48'
TX_HASH = '0x' + 'ab' * 32
PLAN_ID = 'f' * 32
DIAGNOSIS: dict[str, Any] = {
    'bucket': {
        'location': 'ethereum',
        'location_label': TEST_ADDR1,
        'protocol': None,
        'asset': USDC,
    },
    'event_identifier': 5,
    'group_identifier': f'1{TX_HASH}',
    'tx_ref': TX_HASH,
    'detail': f'Transfer to {TEST_ADDR1} failed',
    'balance_after': '-0.000000000000000001',
}


def _run(coroutine: Any) -> Any:
    loop = asyncio.SelectorEventLoop(selectors.SelectSelector())
    try:
        return loop.run_until_complete(coroutine)
    finally:
        loop.close()


def test_sanitize_hides_identifiers_and_hands_out_references() -> None:
    sanitized = sanitize(DIAGNOSIS, privacy_mode='balanced')
    assert TEST_ADDR1 not in str(sanitized) and TX_HASH[2:] not in str(sanitized)
    assert sanitized['bucket']['asset'] == USDC  # public token address, not the user's
    assert sanitized['event_identifier'] == 5
    assert sanitized['balance_after'] == '-0.000000000000000001'
    assert sanitized['detail'].startswith('Transfer to anon_')

    registry = get_reference_registry()
    assert registry.resolve(sanitized['group_identifier'], 'balanced') == f'1{TX_HASH}'
    assert registry.resolve(sanitized['bucket']['location_label'], 'balanced') == TEST_ADDR1
    assert registry.resolve_bucket(sanitized['bucket']['bucket_ref']) == DIAGNOSIS['bucket']
    with pytest.raises(accounting.UnknownReferenceError):
        registry.resolve('anon_0000000000000000', 'balanced')
    with pytest.raises(accounting.UnknownReferenceError):
        registry.resolve(f'1{TX_HASH}', 'balanced')  # raw values are only accepted in raw mode

    raw = sanitize(DIAGNOSIS, privacy_mode='raw')
    assert raw['bucket']['location_label'] == TEST_ADDR1
    assert raw['bucket']['bucket_ref'] == sanitized['bucket']['bucket_ref']
    assert registry.resolve(f'1{TX_HASH}', 'raw') == f'1{TX_HASH}'

    venue = {'location_label': 'kraken'}
    assert sanitize(venue, privacy_mode='balanced') == venue
    assert sanitize(venue, privacy_mode='strict')['location_label'].startswith('anon_')


def test_trace_bucket_resolves_the_reference(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []

    def query_backend(**kwargs: Any) -> BackendOutcome:
        calls.append(kwargs)
        return BackendOutcome(ok=True, result=DIAGNOSIS, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    bucket_ref = sanitize(DIAGNOSIS, privacy_mode='balanced')['bucket']['bucket_ref']

    result = accounting.trace_bucket(bucket_ref=bucket_ref, from_timestamp=None, limit=10, offset=None)  # noqa: E501
    assert calls[0]['json_data'] == {
        'location': 'ethereum',
        'location_label': TEST_ADDR1,
        'protocol': None,
        'asset': USDC,
        'limit': 10,
    }
    assert TEST_ADDR1 not in str(result)
    assert accounting.trace_bucket(bucket_ref='bucket_nope', from_timestamp=None, limit=10, offset=None) == {  # noqa: E501
        'privacy_mode': 'balanced',
        'error': {
            'type': 'unknown_reference',
            'message': 'Unknown or expired bucket reference. Get a fresh one from a diagnosis tool',  # noqa: E501
        },
    }
    assert accounting.verify_remediation_plan('../../users')['error']['type'] == 'unknown_plan'
    assert len(calls) == 1


def test_backend_conflict_code_reaches_the_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    monkeypatch.setattr(accounting, 'run_backend_task', lambda **kwargs: BackendOutcome(
        ok=False,
        result={'code': 'plan_stale'},
        message=f'The events of the plan changed since {TEST_ADDR1}',
        status_code=HTTPStatus.CONFLICT,
    ))
    error = accounting.apply_remediation_plan(plan_id=PLAN_ID, approved_at=1)['error']
    assert error['type'] == 'plan_stale'
    assert TEST_ADDR1 not in error['message']


@pytest.mark.parametrize('client_answer', ['approve', 'decline', 'unsupported'])
def test_apply_remediation_requires_user_approval(
        monkeypatch: pytest.MonkeyPatch,
        client_answer: str,
) -> None:
    """Only an approval the user gives in the client applies a plan; the agent has no way to
    approve it, and a client without approval prompts can't apply plans at all."""
    backend_calls: list[tuple[str, str, dict[str, Any] | None]] = []

    def query_backend(endpoint: str, method: str = 'GET', **kwargs: Any) -> BackendOutcome:
        backend_calls.append((method, endpoint, kwargs.get('json_data')))
        return BackendOutcome(ok=True, result={
            'plan_id': PLAN_ID,
            'kind': 'redecode',
            'state': 'pending',
            'plan': {'applicable_items': 1, 'items': [{
                'status': 'ready',
                'replace_customized': True,
                'bucket_effect_diff': [{
                    'bucket': DIAGNOSIS['bucket'],
                    'current_net': '-1',
                    'proposed_net': '1',
                    'difference': '2',
                }],
            }]},
        }, message='', status_code=HTTPStatus.OK)

    def run_backend_task(endpoint: str, json_data: dict[str, Any], **kwargs: Any) -> BackendOutcome:  # noqa: E501
        backend_calls.append(('TASK', endpoint, json_data))
        return BackendOutcome(ok=True, result={'state': 'applied'}, message='', status_code=HTTPStatus.OK)  # noqa: E501

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(accounting, 'run_backend_task', run_backend_task)
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    monkeypatch.setattr(server, 'premium_gate', lambda: None)
    monkeypatch.setattr(server.McpUsageAnalyticsTracker, 'track', lambda *args, **kwargs: None)
    prompts: list[str] = []

    async def elicitation_callback(  # noqa: RUF029  # the client session awaits it
            context: Any,
            params: types.ElicitRequestParams,
    ) -> types.ElicitResult:
        prompts.append(params.message)
        if client_answer == 'approve':
            return types.ElicitResult(action='accept', content={'approve': True})
        return types.ElicitResult(action='decline')

    async def call() -> dict[str, Any]:
        mcp_server = server.setup_server(
            backend_url='http://backend/api/1',
            timeout=3,
            log_level='ERROR',
            privacy_mode='balanced',
        )
        async with create_connected_server_and_client_session(
            mcp_server,
            elicitation_callback=None if client_answer == 'unsupported' else elicitation_callback,
        ) as client:
            result = await client.call_tool('apply_remediation', {'plan_id': PLAN_ID})
        assert result.structuredContent is not None
        return result.structuredContent

    result = _run(call())
    applied = ('TASK', f'data_issues/remediation_plans/{PLAN_ID}/apply')
    if client_answer == 'approve':
        assert result == {'result': {'state': 'applied'}, 'privacy_mode': 'balanced'}
        assert backend_calls[-1][:2] == applied
        assert backend_calls[-1][2]['approval_method'] == 'mcp_elicitation'  # type: ignore[index]
        prompt, = prompts
        assert 'Replaces events you customized' in prompt
        assert 'net effect -1 -> 1' in prompt
        assert TEST_ADDR1 not in prompt
    elif client_answer == 'decline':
        assert result['error']['type'] == 'approval_declined'
        assert backend_calls[-1] == ('PATCH', f'data_issues/remediation_plans/{PLAN_ID}/reject', {'reason': 'user_decline'})  # noqa: E501
    else:
        assert result['error']['type'] == 'approval_unavailable'
        assert backend_calls == []
    assert all(call[:2] != applied for call in backend_calls) or client_answer == 'approve'


def test_long_running_task_can_be_checked_and_cancelled(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only tasks these tools started can be polled or cancelled, and a finished task's
    result is handed out sanitized."""
    task_id = 42
    pending = BackendOutcome(
        ok=False,
        result=None,
        message='still running',
        status_code=HTTPStatus.ACCEPTED,
        pending_task_id=task_id,
    )
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    monkeypatch.setattr(accounting, 'run_backend_task', lambda **kwargs: pending)
    assert accounting.apply_remediation_plan(plan_id=PLAN_ID, approved_at=1)['error'] == {
        'type': 'still_running',
        'message': 'The backend is still working on it. Check it with get_remediation_task, or '
                   'stop it with cancel_remediation_task',
        'task_id': task_id,
    }
    assert accounting.get_remediation_task(7)['error']['type'] == 'unknown_task'
    assert accounting.cancel_remediation_task(7)['error']['type'] == 'unknown_task'

    polls = iter((
        pending,
        BackendOutcome(ok=True, result=DIAGNOSIS, message='', status_code=HTTPStatus.OK),
    ))
    monkeypatch.setattr(accounting, 'poll_backend_task', lambda task: next(polls))
    assert accounting.get_remediation_task(task_id)['error']['type'] == 'still_running'
    finished = accounting.get_remediation_task(task_id)
    assert finished['result']['event_identifier'] == 5
    assert TEST_ADDR1 not in str(finished)
    assert accounting.get_remediation_task(task_id)['error']['type'] == 'unknown_task'

    calls: list[str] = []

    def query_backend(endpoint: str, method: str) -> BackendOutcome:
        calls.append(f'{method} {endpoint}')
        return BackendOutcome(ok=True, result=True, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(accounting, 'run_backend_task', lambda **kwargs: pending)
    accounting.apply_remediation_plan(plan_id=PLAN_ID, approved_at=1)
    assert accounting.cancel_remediation_task(task_id)['result'] == {
        'cancellation_requested': True,
    }
    assert calls == [f'DELETE tasks/{task_id}']
    assert accounting.cancel_remediation_task(task_id)['error']['type'] == 'unknown_task'


def test_bucket_references_are_dropped_when_the_user_changes(monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: E501
    monkeypatch.setattr(analytics, 'query_settings', lambda: {'mcp_privacy_mode': 'balanced'})
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'alice')
    analytics.sync_privacy_mode()
    bucket_ref = sanitize(DIAGNOSIS, privacy_mode='balanced')['bucket']['bucket_ref']
    assert get_reference_registry().resolve_bucket(bucket_ref) == DIAGNOSIS['bucket']

    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'bob')
    analytics.sync_privacy_mode()
    with pytest.raises(UnknownReferenceError):
        get_reference_registry().resolve_bucket(bucket_ref)


def test_ui_routes_leak_nothing_private() -> None:
    assert sanitize(DIAGNOSIS, privacy_mode='raw')['ui_route'] == (
        f'/history/events?groupIdentifiers=1{TX_HASH}'
    )
    for privacy_mode in ('balanced', 'strict'):
        assert 'ui_route' not in sanitize(DIAGNOSIS, privacy_mode=privacy_mode)

    issue = {'id': 7, 'kind': 'negative_balance', 'state': 'open', 'group_identifier': f'1{TX_HASH}'}  # noqa: E501
    for mode in get_args(PrivacyMode):  # an issue id names nothing private
        sanitized = sanitize({'entries': [issue], 'baseline_issues': [{'issue_id': 8}]}, privacy_mode=mode)  # noqa: E501
        assert sanitized['entries'][0]['issue_ui_route'] == '/history/data-issues/issues?issue=7'
        assert sanitized['baseline_issues'][0]['issue_ui_route'] == '/history/data-issues/issues?issue=8'  # noqa: E501
        assert 'issue_ui_route' not in sanitized
    assert 'issue_ui_route' not in sanitize(DIAGNOSIS, privacy_mode='balanced')

    flags = {'asset_signals': {USDC: ['mixed_scripts', 'link_in_metadata']}}
    assert sanitize(flags, privacy_mode='balanced') == flags


def test_approval_prompt_names_the_event_rewrites() -> None:
    """A bridge link barely moves any balance, so the prompt states the event it rewrites,
    and a redecode states how many events it changes, adds and removes."""
    event = {'location': 'optimism', 'asset': 'ETH', 'amount': '0.995'}
    bridge_prompt = accounting.describe_plan_for_approval({'kind': 'bridge_link', 'plan': {
        'applicable_items': 1,
        'items': [{
            'status': 'ready',
            'current_events': [
                event | {'location': 'ethereum', 'amount': '1', 'event_type': 'deposit', 'event_subtype': 'bridge'},  # noqa: E501
                event | {'event_type': 'receive', 'event_subtype': 'none'},
            ],
            'proposed_events': [
                {'amount': '1', 'event_type': 'deposit', 'event_subtype': 'bridge'},
                {'amount': '0.995', 'event_type': 'withdrawal', 'event_subtype': 'bridge'},
            ],
            'bucket_effect_diff': [],
        }],
    }})
    assert '- 1 ETH on ethereum (deposit/bridge): linked as a bridge leg.' in bridge_prompt
    assert '- 0.995 ETH on optimism (receive/none): becomes withdrawal/bridge, linked as a bridge leg.' in bridge_prompt  # noqa: E501

    redecode_prompt = accounting.describe_plan_for_approval({'kind': 'redecode', 'plan': {
        'applicable_items': 1,
        'items': [{
            'status': 'ready',
            'location': 'ethereum',
            'event_diff': {'changed': [{}], 'added': [{}, {}], 'removed': []},
            'bucket_effect_diff': [],
        }],
    }})
    assert '- Redecodes one ethereum transaction: 1 events changed, 2 added, 0 removed.' in redecode_prompt  # noqa: E501


def test_sanitize_preserves_assets_and_anonymizes_suggested_actions() -> None:
    issue = {
        'id': 42,
        'kind': 'missing_price',
        'state': 'open',
        'event_identifier': 7,
        'group_identifier': f'1{TX_HASH}',
        'bucket': {
            'location': 'ethereum',
            'location_label': TEST_ADDR1,
            'protocol': None,
            'asset': USDC,
        },
        'excluded_assets': [USDC],
        'suggested_actions': [
            {
                'action': 'set_manual_price',
                'params': {
                    'from_asset': USDC,
                    'to_asset': 'USD',
                    'timestamp': 1_700_000_000,
                    'source_type': 'manual',
                },
                'endpoint': 'PUT /api/1/assets/prices/historical',
                'requires_input': ['price'],
            },
            {
                'action': 'ignore_asset',
                'params': {'assets': [USDC]},
                'endpoint': 'PUT /api/1/assets/ignored',
                'requires_input': [],
            },
            {
                'action': 'ignore_action',
                'params': {'data': [f'1{TX_HASH}']},
                'endpoint': 'PUT /api/1/actions/ignored',
                'requires_input': [],
            },
            {
                'action': 'confirm_zero_basis',
                'params': {'disposition': 'confirm_zero_basis'},
                'endpoint': 'PATCH /api/1/data_issues/42/resolve_manually',
                'requires_input': [],
            },
            {
                'action': 'edit_event',
                'params': {'identifier': 7, 'group_identifier': f'1{TX_HASH}'},
                'endpoint': 'PATCH /api/1/history/events',
                'requires_input': ['entry_type'],
            },
            {
                'action': 'add_acquisition',
                'params': {
                    'asset': USDC,
                    'location': 'ethereum',
                    'location_label': TEST_ADDR1,
                    'timestamp': 1_700_000_000_000,
                },
                'endpoint': 'PUT /api/1/history/events',
                'requires_input': ['entry_type', 'sequence_index', 'timestamp'],
            },
        ],
    }

    sanitized = sanitize(issue, privacy_mode='balanced')
    assert TEST_ADDR1 not in str(sanitized)
    assert TX_HASH[2:] not in str(sanitized)
    assert sanitized['issue_ui_route'] == '/history/data-issues/issues?issue=42'
    assert sanitized['excluded_assets'] == [USDC]

    actions = {item['action']: item for item in sanitized['suggested_actions']}
    assert actions['set_manual_price']['params']['from_asset'] == USDC
    assert actions['set_manual_price']['params']['to_asset'] == 'USD'
    assert actions['ignore_asset']['params']['assets'] == [USDC]
    # ignore_action's params.data contains a group_identifier -> anonymized & resolvable
    hashed_group = actions['ignore_action']['params']['data'][0]
    assert hashed_group == sanitized['group_identifier']
    assert get_reference_registry().resolve(hashed_group, 'balanced') == f'1{TX_HASH}'
    assert actions['edit_event']['params']['group_identifier'] == hashed_group
    # params dicts must not get UI route keys injected (even in raw mode)
    assert 'issue_ui_route' not in actions['confirm_zero_basis']['params']
    raw_actions = {
        item['action']: item for item in sanitize(issue, privacy_mode='raw')['suggested_actions']
    }
    assert 'ui_route' not in raw_actions['edit_event']['params']
    assert actions['add_acquisition']['params']['asset'] == USDC
    assert actions['add_acquisition']['params']['location_label'].startswith('anon_')


def test_mcp_list_data_issues_manual_only_and_get_realized_pnl(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def query_backend(**kwargs: Any) -> BackendOutcome:
        calls.append(kwargs)
        if kwargs['endpoint'] == 'data_issues/diagnostics/issues':
            return BackendOutcome(
                ok=True,
                result={'entries': [], 'entries_found': 0, 'asset_signals': {}, 'groups': []},
                message='',
                status_code=HTTPStatus.OK,
            )
        group_by = kwargs['json_data'].get('group_by')
        group_key = USDC if group_by == 'asset' else TEST_ADDR1
        return BackendOutcome(
            ok=True,
            result={
                'total_realized_pnl': '500',
                'total_taxfree_pnl': '0',
                'num_unpriced_events': 0,
                'num_unruled_events': 1,
                'breakdown': [{
                    'group_key': group_key,
                    'realized_pnl': '500',
                    'taxfree_pnl': '0',
                    'basis_removed': '100',
                    'num_events': 1,
                    'num_unpriced_events': 0,
                }],
                'stale': False,
                'method': 'fifo',
                'report_readiness': {
                    'ready': True,
                    'stale': False,
                    'open_issues_count': 0,
                    'open_issues_by_kind': {},
                    'num_unpriced_events': 0,
                    'num_unruled_events': 1,
                    'evaluated_through_ts': 1_700_000_000_000,
                },
            },
            message='',
            status_code=HTTPStatus.OK,
        )

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')

    account_ref = sanitize(DIAGNOSIS, privacy_mode='balanced')['bucket']['location_label']
    accounting.list_data_issues(
        kinds=['missing_price'],
        states=None,
        asset=None,
        location=None,
        account=account_ref,
        limit=10,
        offset=0,
        manual_only=True,
    )
    assert calls[0]['params']['manual_only'] == 'true'
    assert calls[0]['params']['kind'] == 'missing_price'
    assert calls[0]['params']['location_label'] == TEST_ADDR1

    by_asset = accounting.get_realized_pnl(
        from_timestamp=1_600_000_000,
        to_timestamp=1_700_000_000,
        account=account_ref,
        group_by='asset',
    )
    assert calls[1]['endpoint'] == 'history/events/pnl'
    assert calls[1]['json_data'] == {
        'from_timestamp': 1_600_000_000,
        'to_timestamp': 1_700_000_000,
        'location_labels': [TEST_ADDR1],
        'group_by': 'asset',
    }
    assert by_asset['result']['breakdown'][0]['group_key'] == USDC
    assert by_asset['result']['report_readiness']['ready'] is True

    by_account = accounting.get_realized_pnl(group_by='location_label')
    assert by_account['result']['breakdown'][0]['group_key'] == account_ref
    assert TEST_ADDR1 not in str(by_account)


@pytest.mark.parametrize('privacy_mode', ['balanced', 'raw'])
def test_explain_data_issue_next_actions_match_registered_mcp_tool_schemas(
        monkeypatch: pytest.MonkeyPatch,
        privacy_mode: PrivacyMode,
) -> None:
    """Every next_action emitted by explain_data_issue validates against the real FastMCP tool
    input schema and resolves references cleanly in both balanced and raw modes."""
    explanations: dict[int, dict[str, Any]] = {
        1: {
            'issue': {
                'id': 1, 'kind': 'negative_balance', 'state': 'open',
                'bucket': DIAGNOSIS['bucket'], 'ts_end_ms': 1000,
            },
            'facts': {},
            'next_actions': [
                {
                    'tool': 'find_balance_divergence',
                    'arguments': {'issue_id': 1},
                    'why': 'Check processed wallet balances against an archive node',
                },
                {
                    'tool': 'trace_bucket',
                    'arguments': {'bucket': DIAGNOSIS['bucket']},
                    'why': 'See every effect on the bucket up to and after the stop',
                },
                {
                    'tool': 'inspect_transaction',
                    'arguments': {'group_identifier': f'1{TX_HASH}'},
                    'why': 'Compare the decoded effects with the receipt transfers',
                },
                {
                    'tool': 'preview_remediation',
                    'arguments': {'kind': 'redecode', 'group_identifiers': [f'1{TX_HASH}']},
                    'why': 'See what the current decoders would change',
                },
            ],
        },
        2: {
            'issue': {'id': 2, 'kind': 'unmatched_bridge', 'state': 'open'},
            'next_actions': [{
                'tool': 'explain_bridge_match',
                'arguments': {'event_identifier': 11},
                'why': 'See every candidate counterpart and why it was rejected',
            }],
        },
        3: {
            'issue': {'id': 3, 'kind': 'unmatched_exchange_transfer', 'state': 'open'},
            'next_actions': [{
                'tool': 'explain_exchange_transfer_match',
                'arguments': {'event_identifier': 22},
                'why': 'See every candidate counterpart and why it was rejected',
            }],
        },
    }

    def query_backend(endpoint: str, **_kwargs: Any) -> BackendOutcome:
        if endpoint.startswith('data_issues/') and endpoint.endswith('/explanation'):
            issue_id = int(endpoint.split('/')[1])
            return BackendOutcome(
                ok=True,
                result=explanations[issue_id],
                message='',
                status_code=HTTPStatus.OK,
            )
        return BackendOutcome(
            ok=True,
            result={'ok': True},
            message='',
            status_code=HTTPStatus.OK,
        )

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(
        accounting,
        'run_backend_task',
        lambda **_kwargs: BackendOutcome(
            ok=True,
            result={'plan_id': PLAN_ID, 'state': 'pending'},
            message='',
            status_code=HTTPStatus.OK,
        ),
    )
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: privacy_mode)
    monkeypatch.setattr(server, 'premium_gate', lambda: None)
    monkeypatch.setattr(server.McpUsageAnalyticsTracker, 'track', lambda *args, **kwargs: None)

    async def exercise() -> None:
        mcp_server = server.setup_server(
            backend_url='http://backend/api/1',
            timeout=3,
            log_level='ERROR',
            privacy_mode=privacy_mode,
        )
        async with create_connected_server_and_client_session(mcp_server) as session:
            tools_by_name = {
                tool.name: tool for tool in (await session.list_tools()).tools
            }
            registry = get_reference_registry()

            for issue_id in explanations:
                response = accounting.explain_data_issue(issue_id=issue_id)
                actions = response['result']['next_actions']
                for action in actions:
                    tool_name = action['tool']
                    arguments = action['arguments']
                    assert tool_name in tools_by_name
                    schema = tools_by_name[tool_name].inputSchema
                    required = set(schema.get('required', ()))
                    properties = set(schema.get('properties', ()))
                    assert required <= arguments.keys()
                    assert arguments.keys() <= properties

                    # Invoking the real registered FastMCP tool succeeds with zero schema error.
                    call_result = await session.call_tool(tool_name, arguments)
                    assert call_result.isError is False

                    if tool_name == 'trace_bucket':
                        assert 'bucket' not in arguments
                        assert registry.resolve_bucket(arguments['bucket_ref']) == DIAGNOSIS['bucket']  # noqa: E501
                    elif tool_name == 'preview_remediation':
                        assert arguments['kind'] == 'redecode'
                        group_token = arguments['group_identifiers'][0]
                        if privacy_mode == 'balanced':
                            assert group_token.startswith('anon_')
                            assert TX_HASH[2:] not in group_token
                        assert registry.resolve(group_token, privacy_mode) == f'1{TX_HASH}'

    _run(exercise())


def test_explain_exchange_transfer_match_sanitizes_metadata_and_candidates(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    def query_backend(**kwargs: Any) -> BackendOutcome:
        calls.append(kwargs)
        return BackendOutcome(
            ok=True,
            result={
                'movement_event': {
                    'event_identifier': 22,
                    'group_identifier': 'kraken_dep_1',
                    'location': 'kraken',
                    'location_label': 'yabirg',
                    'asset': USDC,
                },
                'direction': 'deposit',
                'fee': {'asset': USDC, 'amount': '0.5'},
                'metadata': {'tx_ref': TX_HASH, 'address': TEST_ADDR1},
                'candidates': [{
                    'event_identifier': 33,
                    'group_identifier': f'1{TX_HASH}',
                    'location': 'ethereum',
                    'location_label': TEST_ADDR1,
                    'asset': USDC,
                    'tx_ref': TX_HASH,
                    'rejection': None,
                }],
                'conclusion': 'unique_eligible_candidate',
            },
            message='',
            status_code=HTTPStatus.OK,
        )

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')

    response = accounting.explain_exchange_transfer_match(event_identifier=22)
    assert calls[0]['endpoint'] == 'data_issues/diagnostics/exchange_transfer_match'
    assert calls[0]['json_data'] == {'event_identifier': 22}
    result = response['result']
    assert TEST_ADDR1 not in str(result)
    assert TX_HASH[2:] not in str(result)
    assert result['fee'] == {'asset': USDC, 'amount': '0.5'}
    assert result['metadata']['tx_ref'].startswith('anon_')
    assert result['metadata']['address'].startswith('anon_')
    assert result['candidates'][0]['asset'] == USDC
    assert result['candidates'][0]['tx_ref'].startswith('anon_')
    assert get_reference_registry().resolve(result['metadata']['tx_ref'], 'balanced') == TX_HASH


def test_withdrawal_preview_privacy(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = get_reference_registry()
    bucket = registry.bucket_reference(DIAGNOSIS['bucket'] | {'asset': 'ETH'})
    block = registry.block_reference('ethereum', 42)
    kind: Final = 'sync_missing_withdrawals'

    def preview(endpoint: str, **kwargs: Any) -> BackendOutcome:
        assert endpoint == 'data_issues/remediation_plans'
        assert kwargs['json_data'] == {
            'kind': kind, 'replace_customized': False, 'block_number': 42, 'address': TEST_ADDR1,
        }
        return BackendOutcome(
            ok=True, status_code=HTTPStatus.OK, message='',
            result={'kind': kind, 'evidence_revision': 'a0' * 32, 'plan': {'items': [{
                'status': 'ready', 'location': 'ethereum', 'block_number': 42,
                'timestamp_ms': 1700000000000, 'saved_digest': 'b0' * 32,
                'withdrawals': [{
                    'validator_index': 7, 'address': TEST_ADDR1, 'amount': '0.125',
                    'group_identifier': 'EW_7_19675',
                }],
            }]}},
        )

    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'strict')
    monkeypatch.setattr(accounting, 'run_backend_task', preview)
    check = accounting.preview_remediation
    assert check(kind, None, False, None, None, bucket, 42)['error']['type'] == 'invalid_input'
    plan = check(kind, None, False, None, None, bucket, block)['result']
    assert TEST_ADDR1 not in str(plan)
    item, = plan['plan']['items']
    assert item['block_ref'] == block and 'block_number' not in item
    assert item['withdrawals'][0]['validator_index'].startswith('anon_')
    assert item['saved_digest'].startswith('anon_')
    assert plan['evidence_revision'].startswith('anon_')
    assert 'EW_7_19675' not in str(plan)
    prompt = accounting.describe_plan_for_approval(plan)
    assert 'Adds 1 Ethereum staking withdrawal on 2023-11-14 UTC (0.125 ETH)' in prompt
    assert block not in prompt and TEST_ADDR1 not in prompt


@pytest.mark.parametrize('mode', ['balanced', 'strict', 'raw'])
def test_staking_privacy(monkeypatch: pytest.MonkeyPatch, mode: PrivacyMode) -> None:
    registry = get_reference_registry()
    bucket = registry.bucket_reference(DIAGNOSIS['bucket'] | {'asset': 'ETH'})
    block = registry.block_reference('ethereum', 42)

    def query(endpoint: str, **kwargs: Any) -> BackendOutcome:
        assert endpoint == 'data_issues/diagnostics/eth_staking'
        assert kwargs['json_data'] == {'from_block': 42, 'to_block': 42, 'address': TEST_ADDR1}
        return BackendOutcome(
            ok=True, status_code=HTTPStatus.OK, message='',
            result={
                'location': 'ethereum', 'entries': [{
                    'validator_index': 7, 'block_number': 42, 'event_identifier': 13,
                }],
            },
        )

    monkeypatch.setattr(accounting, '_privacy_mode', lambda: mode)
    monkeypatch.setattr(accounting, 'query_backend', query)
    check = accounting.reconcile_eth_staking
    boundary = block if mode == 'strict' else 42
    entry, = check(bucket, boundary, boundary)['result']['entries']
    if mode == 'strict':
        assert entry['block_ref'] == block and 'block_number' not in entry
        assert check(bucket, 42, 42)['error']['type'] == 'invalid_input'
    else:
        assert entry['block_number'] == 42
    backend.set_privacy_mode(mode)
    event = EthWithdrawalEvent(
        validator_index=7, timestamp=TimestampMS(1614556800000), amount=FVal(1),
        withdrawal_address=TEST_ADDR1, is_exit=False, identifier=13,
    )
    monkeypatch.setattr(analytics, 'query_history_events_page', lambda **kwargs: {
        'entries': [{'entry': event.serialize()}], 'entries_found': 1,
    })
    session = analytics.AnalyticsSession()
    session.refresh(tables=None, from_timestamp=0, to_timestamp=0, include_ignored_assets=False)
    row, = session.query_sql('select * from history_events', max_rows=1)['rows']
    assert row['identifier'] == entry['event_identifier']
    if mode == 'raw':
        assert row['validator_index'] == entry['validator_index'] == 7
        assert 'validator 7' in row['auto_notes']
    else:
        assert entry['validator_index'].startswith('anon_')
        assert row['validator_index_hash'] == entry['validator_index']
        assert 'validator_index' not in row
        assert 'validator 7' not in row['auto_notes']
    assert check(registry.bucket_reference(DIAGNOSIS['bucket']), 42, 42)['error']['type'] == (
        'unsupported_bucket'
    )


@pytest.mark.parametrize('mode', ['balanced', 'strict', 'raw'])
def test_onchain_investigation(monkeypatch: pytest.MonkeyPatch, mode: PrivacyMode) -> None:
    calls: list[dict[str, Any]] = []
    bucket = DIAGNOSIS['bucket'] | {'location': 'arbitrum one', 'asset': 'ETH'}

    def query_backend(endpoint: str, **kwargs: Any) -> BackendOutcome:
        if endpoint == 'data_issues/7/explanation':
            result: dict[str, Any] = {
                'issue': {'bucket': bucket, 'ts_end_ms': 12345}, 'facts': {},
            }
        else:
            body = kwargs['json_data']
            calls.append(body)
            assert body['address'] == TEST_ADDR1
            assert body['evm_chain'] == 'arbitrum_one'
            assert body['asset'] == 'ETH'
            if endpoint == 'balances/historical/onchain/divergence':
                result = {
                    'status': 'diverged_from_start',
                    'first_diverged': {'group_identifier': TX_HASH, 'block_number': 42},
                    'address': TEST_ADDR1,
                }
            else:
                assert endpoint == 'balances/historical/onchain/changes'
                result = {'address': TEST_ADDR1, 'transactions': [{'group_identifier': TX_HASH}]}
        return BackendOutcome(ok=True, result=result, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, '_privacy_mode', lambda: mode)
    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    boundary = accounting.find_balance_divergence(issue_id=7)['result']
    assert calls[0]['to_timestamp'] == 12
    assert boundary['status'] == 'diverged_from_start'
    ref = boundary['bucket_ref']
    assert accounting.find_balance_divergence(bucket_ref=ref)['result'] == boundary
    assert calls[1]['to_timestamp'] is None
    action, = boundary['next_actions']
    assert action['tool'] == 'compare_onchain_balance_changes'
    if mode == 'strict':
        assert 'block_number' not in str(boundary)
        assert action['arguments']['block_ref'] == boundary['first_diverged']['block_ref']
    else:
        assert action['arguments']['block_number'] == 42
    comparison = accounting.compare_onchain_balance_changes(**action['arguments'])['result']
    assert calls[2]['block_number'] == 42
    assert comparison['transactions'][0]['group_identifier'] == (
        boundary['first_diverged']['group_identifier']
    )
    log = sanitize({'address': TEST_ADDR1, 'topic0': TX_HASH}, privacy_mode=mode)
    for payload in (boundary, comparison, log):
        assert (TEST_ADDR1 in str(payload)) == (mode == 'raw')
        assert (TX_HASH in str(payload)) == (mode == 'raw')


def test_archive_node_guidance(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'strict')
    monkeypatch.setattr(accounting, 'query_backend', lambda **kwargs: BackendOutcome(
        ok=False,
        result={'code': 'archive_node_required'},
        message='Connect an archive RPC node for this chain in rotki Settings > RPC Nodes',
        status_code=HTTPStatus.CONFLICT,
    ))
    registry = get_reference_registry()
    ref = registry.bucket_reference(DIAGNOSIS['bucket'])
    for response in (
        accounting.find_balance_divergence(bucket_ref=ref),
        accounting.compare_onchain_balance_changes(
            ref, block_ref=registry.block_reference('ethereum', 42),
        ),
    ):
        error = response['error']
        assert error['type'] == 'archive_node_required'
        assert error['chain'] == 'ethereum'
        assert error['settings_route'] == '/settings/rpc/'
        assert 'Connect an archive RPC node' in error['message']

    protocol = registry.bucket_reference(DIAGNOSIS['bucket'] | {'protocol': 'aave'})
    assert accounting.find_balance_divergence(bucket_ref=protocol)['error']['type'] == (
        'unsupported_bucket'
    )
    assert accounting.find_balance_divergence(7, ref)['error']['type'] == 'invalid_input'
    assert accounting.find_balance_divergence()['error']['type'] == 'invalid_input'
    assert accounting.compare_onchain_balance_changes('expired', 42)['error']['type'] == (
        'unknown_reference'
    )


def test_strict_transaction_to_archive_comparison(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'strict')
    registry = get_reference_registry()
    bucket = registry.bucket_reference(DIAGNOSIS['bucket'])
    tx = registry.reference(TX_HASH)
    calls = []

    def query_backend(endpoint: str, **kwargs: Any) -> BackendOutcome:
        calls.append(endpoint)
        if endpoint == 'data_issues/diagnostics/transaction':
            return BackendOutcome(ok=True, result={
                'location': 'ethereum',
                'events': [{'sequence_index': 123, 'event_identifier': 7}],
                'transaction_metadata': {
                    'block_number': 238195,
                    'from_address': TEST_ADDR1,
                    'logs': [{'log_index': 123, 'topic0': TX_HASH, 'address': TEST_ADDR1}],
                    'internal_transfers': [{'trace_id': 123, 'to_address': TEST_ADDR1}],
                },
                'receipt_comparison': {'unvalued_token_transfers': [{'log_index': 123}]},
            }, message='', status_code=HTTPStatus.OK)
        assert kwargs['json_data']['block_number'] == 238195
        return BackendOutcome(
            ok=False,
            result={'code': 'archive_data_unavailable'},
            message=f'Failed at block 238195 for {TEST_ADDR1} {TX_HASH}',
            status_code=HTTPStatus.CONFLICT,
        )

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    inspected = accounting.inspect_transaction(tx)
    assert inspected['privacy_mode'] == 'strict'
    assert inspected['result']['events'] == [{'event_identifier': 7}]
    for hidden in ('block_number', '238195', 'log_index', 'trace_id', TEST_ADDR1, TX_HASH):
        assert hidden not in str(inspected)
    ref = inspected['result']['transaction_metadata']['block_ref']
    assert ref.startswith('block_')
    compare = accounting.compare_onchain_balance_changes
    assert compare(bucket, 238195)['error']['type'] == 'invalid_input'
    assert compare(bucket, 238195, ref)['error']['type'] == 'invalid_input'
    assert compare(bucket, block_ref='block_unknown')['error']['type'] == 'unknown_reference'
    other = registry.bucket_reference(DIAGNOSIS['bucket'] | {'location': 'arbitrum one'})
    assert compare(other, block_ref=ref)['error']['type'] == 'unknown_reference'
    assert len(calls) == 1
    unavailable = compare(bucket, block_ref=ref)
    assert unavailable['privacy_mode'] == 'strict'
    assert unavailable['error']['type'] == 'archive_data_unavailable'
    assert '238195' not in str(unavailable)
    assert 'ethereum' in unavailable['error']['message']
    assert len(calls) == 2


def test_privacy_change_discards_inflight_result_and_block_refs(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = {'mcp_privacy_mode': 'raw'}
    monkeypatch.setattr(analytics, 'query_settings', lambda: settings)
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'alice')
    analytics.sync_privacy_mode()
    registry = get_reference_registry()
    ref = registry.block_reference('ethereum', 42)

    def query_backend(**kwargs: Any) -> BackendOutcome:
        settings['mcp_privacy_mode'] = 'strict'
        return BackendOutcome(ok=True, result=DIAGNOSIS, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    response = accounting.inspect_transaction(TX_HASH)
    assert response['privacy_mode'] == 'strict'
    assert response['error']['type'] == 'session_changed'
    assert TEST_ADDR1 not in str(response)
    with pytest.raises(UnknownReferenceError):
        registry.resolve_block(ref, 'ethereum')
    new_ref = registry.block_reference('ethereum', 42)
    assert new_ref != ref
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'bob')
    analytics.sync_privacy_mode()
    with pytest.raises(UnknownReferenceError):
        registry.resolve_block(new_ref, 'ethereum')


def test_archive_timeout_preserves_verified_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'strict')
    bucket_ref = sanitize(DIAGNOSIS, privacy_mode='strict')['bucket']['bucket_ref']

    def timeout(**kwargs: Any) -> None:
        assert kwargs['timeout'] == accounting.DIAGNOSIS_TIMEOUT_SECONDS
        raise requests.exceptions.ReadTimeout(TEST_ADDR1)

    monkeypatch.setattr(requests, 'post', timeout)
    response = accounting.find_balance_divergence(bucket_ref=bucket_ref)
    assert response['privacy_mode'] == 'strict'
    assert response['error']['type'] == 'backend_timeout'
    assert 'timed out' in response['error']['message']
    assert TEST_ADDR1 not in str(response)


@pytest.mark.parametrize('completed', [False, True])
def test_apply_survives_failed_settings_recheck(
        monkeypatch: pytest.MonkeyPatch,
        completed: bool,
) -> None:
    def unavailable() -> None:
        raise BackendQueryError('settings timeout')

    def query(endpoint: str, **kwargs: Any) -> BackendOutcome:
        if endpoint.endswith('/apply'):
            result: dict[str, Any] = {'task_id': 42}
        else:
            assert endpoint == 'tasks/42'
            monkeypatch.setattr(accounting, '_privacy_mode', unavailable)
            result = (
                {'status': 'completed', 'outcome': {'result': DIAGNOSIS}} if completed else
                {'status': 'pending'}
            )
        return BackendOutcome(ok=True, result=result, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    monkeypatch.setattr(accounting, 'APPLY_WAIT_SECONDS', 0)
    monkeypatch.setattr(backend, 'query_backend', query)
    failed = accounting.apply_remediation_plan(PLAN_ID, 1)
    assert failed['privacy_mode'] is None
    assert failed['error']['type'] == 'backend_unavailable'
    assert failed['error']['task_id'] == 42
    assert 'get_remediation_task' in failed['error']['message']
    assert 'result' not in failed
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    if completed:
        monkeypatch.setattr(accounting, 'poll_backend_task', lambda _: pytest.fail('polled twice'))
        retried = accounting.get_remediation_task(42)
        assert retried['result']['event_identifier'] == 5
        assert TEST_ADDR1 not in str(retried)
    else:
        monkeypatch.setattr(accounting, 'query_backend', lambda **kwargs: BackendOutcome(
            ok=True, result=None, message='', status_code=HTTPStatus.OK,
        ))
        assert accounting.cancel_remediation_task(42)['result']['cancellation_requested'] is True
    assert accounting.get_remediation_task(42)['error']['type'] == 'unknown_task'


def test_no_diagnosis_without_verified_privacy_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'alice')
    monkeypatch.setattr(analytics, 'query_settings', dict)
    monkeypatch.setattr(accounting, 'query_backend', lambda **kwargs: pytest.fail('read blocked'))
    response = accounting.get_accounting_health()
    assert response['privacy_mode'] is None
    assert response['error']['type'] == 'backend_unavailable'


def test_error_message_scrubs_entire_transaction_hash() -> None:
    message = accounting.error_result('failed', f'Failed {TX_HASH} for {TEST_ADDR1}')['error']
    registry = get_reference_registry()
    assert message['message'] == (
        f'Failed {registry.reference(TX_HASH)} for {registry.reference(TEST_ADDR1)}'
    )


def test_delayed_wallet_response_cannot_restore_previous_user_references(
        monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'alice')
    monkeypatch.setattr(analytics, 'query_settings', lambda: {'mcp_privacy_mode': 'strict'})
    analytics.sync_privacy_mode()
    registry = get_reference_registry()
    bucket = registry.bucket_reference(DIAGNOSIS['bucket'])
    tx = registry.reference(TX_HASH)

    def query_backend(**kwargs: Any) -> BackendOutcome:
        monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'bob')
        analytics.sync_privacy_mode()
        return BackendOutcome(ok=True, result=DIAGNOSIS, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, 'query_backend', query_backend)
    response = accounting.find_balance_divergence(bucket_ref=bucket)
    assert response['error']['type'] == 'session_changed'
    assert 'result' not in response
    with pytest.raises(UnknownReferenceError):
        registry.resolve_bucket(bucket)
    with pytest.raises(UnknownReferenceError):
        registry.resolve(tx, 'strict')
    assert registry.bucket_reference(DIAGNOSIS['bucket']) != bucket
    assert registry.reference(TX_HASH) != tx


@pytest.mark.parametrize('change', [None, 'user', 'mode'])
def test_completed_task_survives_only_same_session_retry(
        monkeypatch: pytest.MonkeyPatch,
        change: str | None,
) -> None:
    monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'alice')
    monkeypatch.setattr(analytics, 'query_settings', lambda: {'mcp_privacy_mode': 'strict'})
    monkeypatch.setattr(accounting, 'run_backend_task', lambda **kwargs: BackendOutcome(
        ok=False, result=None, message='', status_code=HTTPStatus.ACCEPTED, pending_task_id=42,
    ))
    assert accounting.apply_remediation_plan(PLAN_ID, 1)['error']['task_id'] == 42

    def unavailable() -> dict[str, Any]:
        raise BackendQueryError('settings timeout')

    def complete(task_id: int) -> BackendOutcome:
        assert task_id == 42
        monkeypatch.setattr(analytics, 'query_settings', unavailable)
        return BackendOutcome(ok=True, result=DIAGNOSIS, message='', status_code=HTTPStatus.OK)

    monkeypatch.setattr(accounting, 'poll_backend_task', complete)
    failed = accounting.get_remediation_task(42)
    assert failed['error']['type'] == 'backend_unavailable'
    assert 'result' not in failed
    monkeypatch.setattr(accounting, 'poll_backend_task', lambda _: pytest.fail('polled twice'))
    monkeypatch.setattr(analytics, 'query_settings', lambda: {
        'mcp_privacy_mode': 'raw' if change == 'mode' else 'strict',
    })
    if change == 'user':
        monkeypatch.setattr(analytics, 'query_logged_in_user', lambda: 'bob')
    if change is None:
        assert accounting.cancel_remediation_task(42)['error']['type'] == 'task_completed'
        retried = accounting.get_remediation_task(42)
        assert retried['result']['event_identifier'] == 5
        assert TEST_ADDR1 not in str(retried)
    assert accounting.get_remediation_task(42)['error']['type'] == 'unknown_task'


def test_nft_checks_require_token_specific_balances(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'balanced')
    registry = get_reference_registry()
    nft = registry.bucket_reference(DIAGNOSIS['bucket'] | {
        'asset': f'eip155:1/erc721:{TEST_ADDR1}/182',
    })
    multi = registry.bucket_reference(DIAGNOSIS['bucket'] | {
        'asset': f'eip155:1/erc1155:{TEST_ADDR1}/7',
    })
    monkeypatch.setattr(accounting, 'query_backend', lambda **kwargs: pytest.fail('invalid query'))
    assert accounting.find_balance_divergence(bucket_ref=nft)['error']['type'] == (
        'unsupported_bucket'
    )
    assert accounting.compare_onchain_balance_changes(multi, 42)['error']['type'] == (
        'unsupported_bucket'
    )
    monkeypatch.setattr(accounting, 'query_backend', lambda **kwargs: BackendOutcome(
        ok=True, result={'first_diverged': {'block_number': 42}},
        message='', status_code=HTTPStatus.OK,
    ))
    result = accounting.find_balance_divergence(bucket_ref=multi)['result']
    assert result['first_diverged']['block_number'] == 42
    assert 'next_actions' not in result


def test_staking_adjacent_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    registry = get_reference_registry()
    bucket = registry.bucket_reference(DIAGNOSIS['bucket'] | {'asset': 'ETH'})
    block = registry.block_reference('ethereum', 42)
    calls = []

    def query(**kwargs: Any) -> BackendOutcome:
        calls.append(kwargs['json_data'])
        return BackendOutcome(
            ok=True, status_code=HTTPStatus.OK, message='',
            result={'location': 'ethereum', 'entries': [], 'reward_checks': []},
        )

    monkeypatch.setattr(accounting, '_privacy_mode', lambda: 'strict')
    monkeypatch.setattr(accounting, 'query_backend', query)
    check = accounting.reconcile_eth_staking
    result = check(bucket, block, block)['result']
    assert 'block_number' not in str(result)
    check(bucket, result['previous_block']['block_ref'], result['next_block']['block_ref'])
    assert calls == [
        {'address': TEST_ADDR1, 'from_block': 42, 'to_block': 42},
        {'address': TEST_ADDR1, 'from_block': 41, 'to_block': 43},
    ]
    assert check(bucket, registry.block_reference('base', 41), block)['error']['type'] == (
        'unknown_reference'
    )
