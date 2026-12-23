"""Accounting diagnosis and repair over the rotki backend, privacy filtered for the agent.

Every function here returns a JSON-serializable dict: the backend's diagnosis passed
through references.sanitize, or ``{'error': {...}}``. Errors carry a ``type`` the agent can
act on and a message scrubbed of identifiers.
"""
from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Final, Literal

from rotkehlchen.locations.chains import EVM_CHAIN_ID_TO_LOCATION
from rotkehlchen.mcp.analytics import _scrub_identifiers, sync_privacy_mode
from rotkehlchen.mcp.backend import (
    BackendOutcome,
    BackendQueryError,
    get_backend_config,
    poll_backend_task,
    query_backend,
    run_backend_task,
)
from rotkehlchen.mcp.references import (
    UnknownReferenceError,
    get_reference_registry,
    sanitize,
)

if TYPE_CHECKING:
    from collections.abc import Callable

PLAN_ID_RE: Final = re.compile(r'[0-9a-f]{32}')
# Backend tasks this server started and has not collected the outcome of. Only these can be
# polled or cancelled, so an agent can't touch tasks the user started in rotki.
_pending_tasks: set[int] = set()
DIAGNOSIS_TIMEOUT_SECONDS: Final = 120
PREVIEW_WAIT_SECONDS: Final = 300
APPLY_WAIT_SECONDS: Final = 600
DATA_ISSUES_PAGE: Final = 'rotki: History > Data issues (route /history/data-issues)'


def error_result(error_type: str, message: str, **details: Any) -> dict[str, Any]:
    return {'error': {'type': error_type, 'message': _scrub_identifiers(message), **details}}


def _privacy_mode() -> Any:
    sync_privacy_mode()
    return get_backend_config().privacy_mode


def _outcome(
        outcome: BackendOutcome,
        privacy_mode: Any,
        location: str | None = None,
) -> dict[str, Any]:
    if outcome.pending_task_id is not None:
        _pending_tasks.add(outcome.pending_task_id)
        return error_result(
            'still_running',
            'The backend is still working on it. Check it with get_remediation_task, or stop '
            'it with cancel_remediation_task',
            task_id=outcome.pending_task_id,
        )
    if not outcome.ok:
        code = outcome.result.get('code') if isinstance(outcome.result, dict) else None
        message = outcome.message
        if privacy_mode == 'strict':
            message = 'Request failed. Backend details are hidden in strict mode.'
        return error_result(code or f'backend_http_{outcome.status_code}', message)
    return {
        'result': sanitize(outcome.result, privacy_mode=privacy_mode, location=location),
    }


def _call(
        fn: Callable[[Any], dict[str, Any]],
        plan_id: str | None = None,
) -> dict[str, Any]:
    """Run fn with the current privacy mode, turning transport and reference failures into
    structured errors. A plan id goes into the endpoint path, so its format is checked."""
    if plan_id is not None and PLAN_ID_RE.fullmatch(plan_id) is None:
        return error_result('unknown_plan', 'Not a remediation plan id')
    try:
        mode = _privacy_mode()
        generation = get_reference_registry().generation
        try:
            response = fn(mode)
        except UnknownReferenceError as e:
            return error_result('unknown_reference', str(e)) | {'privacy_mode': mode}

        # An archive request may outlast the user or mode under which it was started.
        current = _privacy_mode()
        if current != mode or generation != get_reference_registry().generation:
            return error_result(
                'session_changed',
                'The user or privacy mode changed. Discard old results and repeat diagnosis. '
                'Check the status of any requested repair before taking further action.',
            ) | {'privacy_mode': current}
        return response | {'privacy_mode': mode}
    except BackendQueryError:
        return error_result(
            'backend_unavailable',
            'Cannot verify settings or reach rotki. Check the connection and retry.',
        ) | {'privacy_mode': None}


def get_accounting_health() -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint='data_issues/diagnostics/health',
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode) | {'ui': DATA_ISSUES_PAGE})


def list_data_issues(
        kinds: list[str] | None,
        states: list[str] | None,
        asset: str | None,
        location: str | None,
        account: str | None,
        limit: int,
        offset: int,
        manual_only: bool = False,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        params: dict[str, Any] = {'limit': limit, 'offset': offset}
        if kinds:
            params['kind'] = ','.join(kinds)
        if states:
            params['state'] = ','.join(states)
        if asset is not None:
            params['asset'] = asset
        if location is not None:
            params['location'] = location
        if account is not None:
            params['location_label'] = get_reference_registry().resolve(account, privacy_mode)
        if manual_only:
            params['manual_only'] = 'true'
        return _outcome(query_backend(
            endpoint='data_issues/diagnostics/issues',
            params=params,
            timeout=DIAGNOSIS_TIMEOUT_SECONDS,
        ), privacy_mode)

    return _call(run)


def get_realized_pnl(
        from_timestamp: int | None = None,
        to_timestamp: int | None = None,
        asset: str | None = None,
        location: str | None = None,
        account: str | None = None,
        group_by: str | None = None,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        body: dict[str, Any] = {}
        if from_timestamp is not None:
            body['from_timestamp'] = from_timestamp
        if to_timestamp is not None:
            body['to_timestamp'] = to_timestamp
        if asset is not None:
            body['asset'] = asset
        if location is not None:
            body['location'] = location
        if account is not None:
            body['location_labels'] = [get_reference_registry().resolve(account, privacy_mode)]
        if group_by is not None:
            body['group_by'] = group_by
        outcome = query_backend(
            endpoint='history/events/pnl',
            method='POST',
            json_data=body,
            timeout=DIAGNOSIS_TIMEOUT_SECONDS,
        )
        response = _outcome(outcome, privacy_mode)
        if (
            group_by in ('asset', 'location_label') and
            'result' in response and
            isinstance(outcome.result, dict)
        ):
            key_kind = 'asset' if group_by == 'asset' else 'location_label'
            for raw_row, sanitized_row in zip(
                outcome.result.get('breakdown', ()),
                response['result'].get('breakdown', ()),
                strict=False,
            ):
                if isinstance(raw_key := raw_row.get('group_key'), str):
                    sanitized_row['group_key'] = sanitize(
                        raw_key,
                        privacy_mode=privacy_mode,
                        key=key_kind,
                    )
        return response

    return _call(run)


def explain_data_issue(issue_id: int) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint=f'data_issues/{issue_id}/explanation',
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode))


def trace_bucket(
        bucket_ref: str,
        from_timestamp: int | None,
        limit: int,
        offset: int | None,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        bucket = get_reference_registry().resolve_bucket(bucket_ref)
        body: dict[str, Any] = {
            'location': bucket['location'],
            'location_label': bucket['location_label'],
            'protocol': bucket['protocol'],
            'asset': bucket['asset'],
            'limit': limit,
        }
        if from_timestamp is not None:
            body['from_timestamp'] = from_timestamp
        if offset is not None:
            body['offset'] = offset
        return _outcome(query_backend(
            endpoint='data_issues/diagnostics/bucket_trace',
            method='POST',
            json_data=body,
            timeout=DIAGNOSIS_TIMEOUT_SECONDS,
        ), privacy_mode)

    return _call(run)


def _query_wallet(
        bucket: dict[str, Any],
        privacy_mode: Any,
        block_number: int | None = None,
        to_timestamp: int | None = None,
) -> dict[str, Any]:
    chain = next((
        chain_id.to_name() for chain_id, location in EVM_CHAIN_ID_TO_LOCATION.items()
        if location == bucket['location']
    ), None)
    if chain is None or bucket['protocol'] or not bucket['location_label']:
        return error_result('unsupported_bucket', 'Select an EVM wallet bucket outside a protocol')

    body = {
        'evm_chain': chain,
        'address': bucket['location_label'],
        'asset': bucket['asset'],
    }
    if block_number is not None:
        body['block_number'] = block_number
        endpoint = 'balances/historical/onchain/changes'
    else:
        body['to_timestamp'] = to_timestamp
        endpoint = 'balances/historical/onchain/divergence'

    response = _outcome(query_backend(
        endpoint=endpoint,
        method='POST',
        json_data=body,
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode, location=bucket['location'])
    if 'result' in response:
        result = response['result']
        result['bucket_ref'] = get_reference_registry().bucket_reference(bucket)
        block_key = 'block_ref' if privacy_mode == 'strict' else 'block_number'
        if (boundary := result.get('first_diverged')) and boundary.get(block_key):
            result['next_actions'] = [{
                'tool': 'compare_onchain_balance_changes',
                'arguments': {
                    'bucket_ref': result['bucket_ref'],
                    block_key: boundary[block_key],
                },
                'why': 'Check whether this block changed the wallet as recorded locally',
            }]
    elif response['error']['type'] in ('archive_node_required', 'archive_data_unavailable'):
        message = (
            f'Connect an archive RPC node for {chain} in Settings > RPC Nodes and retry.'
            if response['error']['type'] == 'archive_node_required' else
            f'Archive data unavailable for {chain}. Check historical coverage and retry.'
        )
        response['error'].update(chain=chain, settings_route='/settings/rpc/', message=message)
    return response


def find_balance_divergence(
        issue_id: int | None = None,
        bucket_ref: str | None = None,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        if (issue_id is None) == (bucket_ref is None):
            return error_result('invalid_input', 'Provide exactly one of issue_id or bucket_ref')
        if bucket_ref is not None:
            return _query_wallet(get_reference_registry().resolve_bucket(bucket_ref), privacy_mode)

        outcome = query_backend(
            endpoint=f'data_issues/{issue_id}/explanation',
            timeout=DIAGNOSIS_TIMEOUT_SECONDS,
        )
        if not outcome.ok:
            return _outcome(outcome, privacy_mode)

        issue = outcome.result['issue']
        timestamp = issue['ts_end_ms']
        if (context := outcome.result['facts'].get('missing_cost_basis_context')) is not None:
            stop = context['balance_stop']
            timestamp = (
                stop['timestamp'] if stop and stop['applies_to_first_shortfall']
                else context['first_shortfall']['timestamp']
            )
        return _query_wallet(issue['bucket'], privacy_mode, to_timestamp=timestamp // 1000)

    return _call(run)


def compare_onchain_balance_changes(
        bucket_ref: str,
        block_number: int | None = None,
        block_ref: str | None = None,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        registry = get_reference_registry()
        bucket = registry.resolve_bucket(bucket_ref)
        if privacy_mode == 'strict':
            if block_ref is None or block_number is not None:
                return error_result(
                    'invalid_input', 'Strict mode requires only a block_ref from this session',
                )
            number = registry.resolve_block(block_ref, bucket['location'])
        elif block_number is None or block_ref is not None:
            return error_result('invalid_input', 'Use only block_number in this privacy mode')
        else:
            number = block_number
        return _query_wallet(bucket, privacy_mode, block_number=number)

    return _call(run)


def inspect_transaction(group_identifier: str) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint='data_issues/diagnostics/transaction',
        method='POST',
        json_data={'group_identifier': get_reference_registry().resolve(
            group_identifier,
            privacy_mode,
        )},
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode))


def explain_bridge_match(event_identifier: int) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint='data_issues/diagnostics/bridge_match',
        method='POST',
        json_data={'event_identifier': event_identifier},
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode))


def explain_exchange_transfer_match(event_identifier: int) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint='data_issues/diagnostics/exchange_transfer_match',
        method='POST',
        json_data={'event_identifier': event_identifier},
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode))


def preview_remediation(
        kind: Literal['redecode', 'bridge_link'],
        group_identifiers: list[str] | None,
        replace_customized: bool,
        bridge_event_identifier: int | None,
        matched_event_identifier: int | None,
) -> dict[str, Any]:
    def run(privacy_mode: Any) -> dict[str, Any]:
        body: dict[str, Any] = {'kind': kind, 'replace_customized': replace_customized}
        if group_identifiers is not None:
            registry = get_reference_registry()
            body['group_identifiers'] = [
                registry.resolve(group, privacy_mode) for group in group_identifiers
            ]
        if bridge_event_identifier is not None:
            body['bridge_event_identifier'] = bridge_event_identifier
        if matched_event_identifier is not None:
            body['matched_event_identifier'] = matched_event_identifier
        return _outcome(run_backend_task(
            endpoint='data_issues/remediation_plans',
            json_data=body,
            wait_seconds=PREVIEW_WAIT_SECONDS,
        ), privacy_mode)

    return _call(run)


def get_remediation_plan(plan_id: str) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint=f'data_issues/remediation_plans/{plan_id}',
    ), privacy_mode), plan_id=plan_id)


def reject_remediation_plan(plan_id: str, reason: str) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint=f'data_issues/remediation_plans/{plan_id}/reject',
        method='PATCH',
        json_data={'reason': reason},
    ), privacy_mode), plan_id=plan_id)


def apply_remediation_plan(plan_id: str, approved_at: int) -> dict[str, Any]:
    """Apply a plan the user approved through an MCP elicitation. Only the apply tool, after
    the user accepted, calls this."""
    return _call(lambda privacy_mode: _outcome(run_backend_task(
        endpoint=f'data_issues/remediation_plans/{plan_id}/apply',
        json_data={'approval_method': 'mcp_elicitation', 'approved_at': approved_at},
        wait_seconds=APPLY_WAIT_SECONDS,
    ), privacy_mode), plan_id=plan_id)


def verify_remediation_plan(plan_id: str) -> dict[str, Any]:
    return _call(lambda privacy_mode: _outcome(query_backend(
        endpoint=f'data_issues/remediation_plans/{plan_id}/verification',
        timeout=DIAGNOSIS_TIMEOUT_SECONDS,
    ), privacy_mode), plan_id=plan_id)


def get_remediation_task(task_id: int) -> dict[str, Any]:
    """The outcome of a preview or apply that outlasted its wait, once it finished."""
    if task_id not in _pending_tasks:
        return error_result('unknown_task', 'Not a pending task started by these tools')

    def run(privacy_mode: Any) -> dict[str, Any]:
        if (outcome := poll_backend_task(task_id)).pending_task_id is None:
            _pending_tasks.discard(task_id)
        return _outcome(outcome, privacy_mode)

    return _call(run)


def cancel_remediation_task(task_id: int) -> dict[str, Any]:
    """Ask the backend to cancel a pending preview or apply started by these tools."""
    if task_id not in _pending_tasks:
        return error_result('unknown_task', 'Not a pending task started by these tools')

    def run(privacy_mode: Any) -> dict[str, Any]:
        outcome = query_backend(endpoint=f'tasks/{task_id}', method='DELETE')
        if outcome.ok:
            _pending_tasks.discard(task_id)
            return {'result': {'cancellation_requested': True}, 'privacy_mode': privacy_mode}
        return _outcome(outcome, privacy_mode)

    return _call(run)


def _describe_rewrite(current: dict[str, Any], proposed: dict[str, Any]) -> str:
    """One line saying what linking a bridge leg does to one of the two events."""
    kind = f'{current["event_type"]}/{current["event_subtype"]}'
    new_kind = f'{proposed["event_type"]}/{proposed["event_subtype"]}'
    line = f'- {current["amount"]} {current["asset"]} on {current["location"]} ({kind})'
    changes = [f'becomes {new_kind}'] if new_kind != kind else []
    if proposed['amount'] != current['amount']:
        changes.append(f'amount becomes {proposed["amount"]}')
    return f'{line}: {", ".join(changes)}, linked as a bridge leg.' if changes else (
        f'{line}: linked as a bridge leg.'
    )


def describe_plan_for_approval(plan: dict[str, Any]) -> str:
    """A plain summary of a sanitized plan, for the user to approve or decline.

    It names assets, locations and exact amounts but no account or transaction identifier,
    since an approval prompt may be shown to the model as well as to the user.
    """
    body = plan['plan']
    lines = [
        f'rotki wants to apply a {plan["kind"].replace("_", " ")} repair to your history.',
        f'Applicable changes: {body.get("applicable_items", 0)} of {len(body["items"])}.',
    ]
    for item in body['items']:
        if item.get('status') != 'ready':
            continue
        if plan['kind'] == 'bridge_link':
            lines.extend(map(
                _describe_rewrite,
                item.get('current_events', []),
                item.get('proposed_events', []),
                strict=False,
            ))
        elif (diff := item.get('event_diff')) is not None:
            lines.append(
                f'- Redecodes one {item.get("location")} transaction: '
                f'{len(diff["changed"])} events changed, {len(diff["added"])} added, '
                f'{len(diff["removed"])} removed.',
            )
        if item.get('replace_customized'):
            lines.append('- Replaces events you customized in one transaction.')
        if item.get('has_matched_events'):
            lines.append('- Drops matched links of one transaction; they must be matched again.')
        lines.extend(
            f'- {entry["bucket"]["asset"]} on {entry["bucket"]["location"]}'
            f'{" in " + entry["bucket"]["protocol"] if entry["bucket"].get("protocol") else ""}'
            f': net effect {entry["current_net"]} -> {entry["proposed_net"]}'
            for entry in item.get('bucket_effect_diff', [])
        )
    lines.append(
        'The affected range is reprocessed afterwards. Review the exact changes in rotki '
        'before approving if unsure.',
    )
    return '\n'.join(lines)
