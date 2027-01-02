import asyncio
from typing import Any, Literal

from mcp import types
from mcp.server.fastmcp import Context  # noqa: TC002  # FastMCP injects it by its annotation
from pydantic import BaseModel, Field

from rotkehlchen.mcp import accounting
from rotkehlchen.mcp.registry import register_tool
from rotkehlchen.utils.misc import ts_now


class RemediationApproval(BaseModel):
    approve: bool = Field(description='Apply this repair to my rotki history')


@register_tool(name='get_accounting_health')
async def get_accounting_health() -> dict[str, Any]:
    """Start here: whether rotki's derived historical balances can be trusted, and why not.

    ``status`` is the first that applies: ``disabled``, ``unprocessed``,
    ``processing_pending`` (events changed since the last pass), ``blocked`` (a balance bucket
    stopped processing), ``mismatch`` (a derived balance with history disagrees with the
    chain), ``observed_only_mismatch`` (the only disagreements are holdings with no history at
    all, often unsolicited airdrops; see ``comparison_coverage.mismatch_breakdown``),
    ``unverified`` (buckets not compared, or transactions not decoded yet) or ``healthy``.
    Unverified is not healthy: only ``reconciled`` buckets were checked against the chain. An
    observed-only holding is not proven spam: one received in a missed transaction looks alike.

    Also returns the relevant settings, processing freshness, comparison coverage with reason
    codes per status, the stopped buckets (each with a ``bucket_ref`` for ``trace_bucket``),
    pending decoding, issue counts and which chains have an archive node. Read-only: nothing is
    refreshed or reprocessed.

    About every accounting tool: asset names, symbols and notes are never returned, since a
    scam token controls them. ``asset_signals`` instead flags assets whose metadata looks
    deceptive (``spam_flagged``, ``mixed_scripts``, ``invisible_characters``,
    ``link_in_metadata``, ``unknown_asset``). A flag is evidence, not a verdict, and an asset
    without flags is not vouched for. Links into rotki to give the user: every data issue
    carries an ``issue_ui_route`` that opens it, in every privacy mode. In ``raw`` mode results
    naming a transaction also carry a ``ui_route`` that opens its events.
    """
    return await asyncio.to_thread(accounting.get_accounting_health)


@register_tool(name='list_data_issues')
async def list_data_issues(
        kinds: list[str] | None = None,
        states: list[str] | None = None,
        asset: str | None = None,
        location: str | None = None,
        account: str | None = None,
        limit: int = 50,
        offset: int = 0,
        manual_only: bool = False,
) -> dict[str, Any]:
    """List the data issues of rotki's accounting inbox, with issues of one transaction grouped.

    - ``kinds``: any of ``negative_balance``, ``invalid_event_amount``,
      ``current_balance_mismatch``, ``rebasing_token``, ``unmatched_bridge``,
      ``missing_price``, ``missing_cost_basis``, ``incomplete_swap``,
      ``unmatched_exchange_transfer``. All by default.
    - ``states``: any of ``open``, ``auto_remediating``, ``unresolved``, ``resolved``,
      ``dismissed``. Defaults to the actionable ones (open, auto_remediating, unresolved).
    - ``account``: an account reference (``anon_…``) from another tool.
    - ``manual_only``: when true, returns only manually confirmed (``manual: true``) resolved
      issues so past sign-offs can be audited.

    Each entry includes ``suggested_actions`` describing the available remediations. ``groups``
    lists transactions with several issues. That they share a cause is a hypothesis to check
    with ``inspect_transaction``, not an established fact. A ``current_balance_mismatch`` says
    whether it is ``observed_only`` (a holding with no history at all), to be weighed with the
    ``asset_signals`` of its asset. Call ``explain_data_issue`` with an issue ``id`` for its
    evidence.
    """
    return await asyncio.to_thread(
        accounting.list_data_issues,
        kinds=kinds,
        states=states,
        asset=asset,
        location=location,
        account=account,
        limit=limit,
        offset=offset,
        manual_only=manual_only,
    )


@register_tool(name='get_realized_pnl')
async def get_realized_pnl(
        from_timestamp: int | None = None,
        to_timestamp: int | None = None,
        asset: str | None = None,
        location: str | None = None,
        account: str | None = None,
        group_by: Literal[
            'asset', 'location', 'location_label', 'protocol', 'day', 'week', 'month', 'year',
        ] | None = None,
) -> dict[str, Any]:
    """Query materialized realized PnL and report readiness for a filter or tax window.

    ``total_realized_pnl`` is taxable only. Add ``total_taxfree_pnl`` to get overall PnL.
    In each ``breakdown`` row, add taxable ``realized_pnl`` and ``taxfree_pnl`` the same way.

    Also returns
    ``num_unpriced_events``, ``num_unruled_events`` (non-blocking), and ``report_readiness``:
    - ``ready``: true iff ``stale`` is false and zero open/unresolved/auto-remediating
      ``data_issues`` exist with ``ts_start <= evaluated_through_ts`` (including pre-window
      issues that could corrupt carried-over lot basis).
    - ``open_issues_by_kind``: counts of blocking issues by ``IssueKind``; inspect them with
      ``list_data_issues`` and ``explain_data_issue``.

    Timestamps are Unix seconds. ``account`` is an account reference (``anon_…``) from another
    tool. Read-only: nothing is refreshed or reprocessed.
    """
    return await asyncio.to_thread(
        accounting.get_realized_pnl,
        from_timestamp=from_timestamp,
        to_timestamp=to_timestamp,
        asset=asset,
        location=location,
        account=account,
        group_by=group_by,
    )


@register_tool(name='explain_data_issue')
async def explain_data_issue(issue_id: int) -> dict[str, Any]:
    """Explain one data issue from the backend's evidence.

    Returns, kept apart on purpose:

    - ``facts``: what the evidence establishes, with exact decimal amounts (the balance before
      the event, the shortfall, whether the bucket is stopped at this very event).
    - ``hypotheses``: possible causes, each with its ``basis``. Never present one as fact.
    - ``confirmed_conflicts``: contradictions between the issue and the bucket's real state,
      e.g. a dismissed issue whose bucket is still stopped. Dismissing is not repairing.
    - ``trigger_event`` with the rule that decided its balance effects,
      ``same_transaction_effects_on_bucket``, ``affected_later_history`` (events the stop
      kept from being applied), ``missing_prerequisites`` and ``next_actions``.
    """
    return await asyncio.to_thread(accounting.explain_data_issue, issue_id=issue_id)


@register_tool(name='trace_bucket')
async def trace_bucket(
        bucket_ref: str,
        from_timestamp: int | None = None,
        limit: int = 200,
        offset: int | None = None,
) -> dict[str, Any]:
    """Replay every event's effect on one balance bucket, in processing order.

    A bucket is one (location, account, protocol, asset) balance. ``bucket_ref`` comes from
    any other accounting tool. Each row has the exact ``signed_amount``, ``balance_before`` and
    ``balance_after`` as decimal strings, the ``rule`` that produced the effect, the
    ``stored_balance`` of the last processing pass (a differing one means stale metrics) and a
    ``status``: ``applied``, ``stop`` (the balance went negative or an event had a negative
    amount, so processing of the bucket stopped), ``negative_awaiting_rebase_reconciliation``
    or ``skipped_after_stop``.

    Do not recompute balances yourself: the arithmetic here is exact decimal, while SQL over
    ``amount_float`` is binary floating point. ``timestamp_ms`` is in milliseconds, and so is
    ``from_timestamp``. Without ``offset`` the page starts just before the stop.
    """
    return await asyncio.to_thread(
        accounting.trace_bucket,
        bucket_ref=bucket_ref,
        from_timestamp=from_timestamp,
        limit=limit,
        offset=offset,
    )


@register_tool(name='find_balance_divergence')
async def find_balance_divergence(
        issue_id: int | None = None,
        bucket_ref: str | None = None,
) -> dict[str, Any]:
    """Locate a persistent EVM wallet mismatch using the configured archive node.

    Give exactly one of issue_id (through the issue or earlier cost-basis cause) or bucket_ref
    (all processed checkpoints). Inspect last_matching and first_diverged, including their
    blocks, timestamps in seconds, group references and balances. A missing event may lie
    anywhere between them. diverged_from_start means the first checkpoint already differs.
    no_checkpoints means there was nothing to check. no_divergence cannot exclude transient
    errors or events after processing stopped. Check the suspect block directly in those cases.
    Supports native assets, ERC20 and individual ERC1155 tokens. ERC721 is unsupported.
    On archive_node_required, tell the user which chain needs an archive RPC in Settings.
    """
    return await asyncio.to_thread(accounting.find_balance_divergence, issue_id, bucket_ref)


@register_tool(name='compare_onchain_balance_changes')
async def compare_onchain_balance_changes(
        bucket_ref: str,
        block_number: int | None = None,
        block_ref: str | None = None,
) -> dict[str, Any]:
    """Verify one EVM wallet bucket against archive balances at block N-1 and N (N >= 1).

    Use bucket_ref and exactly one block argument from find_balance_divergence or
    inspect_transaction on the same chain. Strict mode requires block_ref. Balanced and raw
    require block_number. Compares native or ERC20 movement to all locally recorded wallet
    effects for that block, including gas. A discrepancy confirms a block-level difference.
    Local history can be incomplete, and rebases or transfer fees can affect balances. Never
    attribute the difference to one transaction from this result alone. Report unavailable
    archive data explicitly and suggest Settings > RPC Nodes for archive_node_required.
    """
    return await asyncio.to_thread(
        accounting.compare_onchain_balance_changes, bucket_ref, block_number, block_ref,
    )


@register_tool(name='inspect_transaction')
async def inspect_transaction(group_identifier: str) -> dict[str, Any]:
    """Inspect all events of one transaction and compare them with its saved receipt.

    ``group_identifier`` is a reference from another tool, or a ``group_identifier_hash`` from
    the analytics tables. Returns every event with its customization state, balance effects
    and the rule behind them, the net effect per bucket, and for EVM transactions a
    ``receipt_comparison``: the net per account and asset that the receipt's transfers show
    against what the decoded events record. A discrepancy is evidence, not a verdict:
    wrapping, rebasing, fee-on-transfer and spam tokens differ legitimately. Read-only: the
    saved receipt is used, nothing is queried. transaction_metadata includes the locally
    recorded block, type, value in wei, selector, receipt status, logs and internal transfers.
    Strict mode returns block_ref and omits log, trace and sequence indexes. In both masked modes
    topic0 is an opaque reference. Even agreement can reflect faulty indexer
    data. Verify wallet changes with compare_onchain_balance_changes.
    """
    return await asyncio.to_thread(
        accounting.inspect_transaction,
        group_identifier=group_identifier,
    )


@register_tool(name='reconcile_eth_staking')
async def reconcile_eth_staking(
        bucket_ref: str,
        from_block: int | str,
        to_block: int | str,
) -> dict[str, Any]:
    """Check Ethereum withdrawal evidence for an ETH wallet over 1-32 consecutive blocks.

    Both boundaries are inclusive. Use session block references in strict mode and numbers
    otherwise. Includes untracked validators. A withdrawal missing in the window could have
    a different local timestamp outside it. Check adjacent blocks before recommending sync.
    In strict mode previous_block and next_block provide block_ref values for the adjacent
    blocks, even when the scan has no entries. Use them to expand the range up to 32 blocks.
    reward_checks lists fee-recipient or local reward groups to investigate with
    compare_onchain_balance_changes. It does not verify MEV payments or execution fees.
    """
    return await asyncio.to_thread(
        accounting.reconcile_eth_staking, bucket_ref, from_block, to_block,
    )


@register_tool(name='explain_bridge_match')
async def explain_bridge_match(event_identifier: int) -> dict[str, Any]:
    """Explain why a bridge leg is or isn't matched with its counterpart on the other chain.

    Lists every candidate the matcher considers, with its ``rejection`` reason
    (``amount_mismatch``, ``same_location``, ``bridge_data_conflict``,
    ``counterparty_mismatch``, ``not_a_counterpart_event``, ``already_linked_or_ignored``,
    ``outside_time_window`` …), the searched window, the leg's ``missing_metadata`` and a
    ``conclusion``. ``zero_eligible_candidates`` does not prove no counterpart exists: it may
    be on an untracked account, not pulled or decoded yet, or outside the searched range.
    """
    return await asyncio.to_thread(
        accounting.explain_bridge_match,
        event_identifier=event_identifier,
    )


@register_tool(name='explain_exchange_transfer_match')
async def explain_exchange_transfer_match(event_identifier: int) -> dict[str, Any]:
    """Explain why an exchange deposit or withdrawal is or isn't matched with an on-chain or
    other-exchange counterpart.

    Lists candidate events considered by the asset-movement matcher, with each candidate's
    ``rejection`` reason (``amount_mismatch``, ``wrong_direction``, ``same_location``,
    ``protocol_counterparty``, ``conflicting_exchange_event``, ``internal_transfer``,
    ``already_linked``, ``outside_time_window`` …), the searched window and expected amounts
    (including fee adjustments), ``rejection_counts`` (including omitted gas fees) and a
    ``conclusion``. ``zero_eligible_candidates`` does not prove no counterpart exists: it may
    be on an untracked account, not pulled or decoded yet, outside the searched range, or an
    external transfer.
    """
    return await asyncio.to_thread(
        accounting.explain_exchange_transfer_match,
        event_identifier=event_identifier,
    )


@register_tool(name='preview_remediation')
async def preview_remediation(
        kind: Literal['redecode', 'bridge_link'],
        group_identifiers: list[str] | None = None,
        replace_customized: bool = False,
        bridge_event_identifier: int | None = None,
        matched_event_identifier: int | None = None,
) -> dict[str, Any]:
    """Preview a bounded repair and save it as a plan. Nothing in the history changes.

    - ``redecode``: re-decode ``group_identifiers`` (up to 20 transactions) with the current
      decoders. Works on ordinary events too, e.g. old events missing metadata today's
      decoders emit. A transaction with customized events is only replaced when
      ``replace_customized`` is true; otherwise it is shown as ``blocked_by_customization``.
    - ``bridge_link``: link ``bridge_event_identifier`` with ``matched_event_identifier``. The
      candidate must be one ``explain_bridge_match`` reports as eligible.

    Returns the plan: per item the event-level diff, the exact ``bucket_effect_diff``, the
    affected buckets with their current stops and open issues, the remaining uncertainty and
    when the plan expires. Show the user what it changes, then call ``apply_remediation``.
    """
    return await asyncio.to_thread(
        accounting.preview_remediation,
        kind=kind,
        group_identifiers=group_identifiers,
        replace_customized=replace_customized,
        bridge_event_identifier=bridge_event_identifier,
        matched_event_identifier=matched_event_identifier,
    )


@register_tool(name='apply_remediation')
async def apply_remediation(plan_id: str, ctx: Context) -> dict[str, Any]:
    """Ask the user to approve a previewed plan and, if they do, apply and verify it.

    The user approves in their MCP client through an approval prompt that rotki sends; you
    can't approve on their behalf, and a client without approval prompts can't apply plans.
    A declined plan is rejected for good. The backend refuses expired plans and plans whose
    events changed since the preview: preview again in that case.

    After applying, the affected range is reprocessed and the result verified: see
    ``verify_remediation`` for how to read the verdict.
    """
    if not ctx.session.check_client_capability(types.ClientCapabilities(
        elicitation=types.ElicitationCapability(),
    )):
        return accounting.error_result(
            'approval_unavailable',
            'This MCP client cannot show approval prompts, so the plan cannot be applied '
            "from here. A transaction can instead be redecoded from rotki's history view",
        )

    plan = await asyncio.to_thread(accounting.get_remediation_plan, plan_id=plan_id)
    if 'error' in plan:
        return plan
    if (state := plan['result']['state']) != 'pending':
        return accounting.error_result('plan_not_pending', f'The plan is {state}')

    answer = await ctx.elicit(
        message=accounting.describe_plan_for_approval(plan['result']),
        schema=RemediationApproval,
    )
    if answer.action != 'accept' or answer.data.approve is not True:
        await asyncio.to_thread(
            accounting.reject_remediation_plan,
            plan_id=plan_id,
            reason=f'user_{answer.action}' if answer.action != 'accept' else 'user_declined',
        )
        return accounting.error_result('approval_declined', 'The user did not approve the plan')

    return await asyncio.to_thread(
        accounting.apply_remediation_plan,
        plan_id=plan_id,
        approved_at=ts_now(),
    )


@register_tool(name='verify_remediation')
async def verify_remediation(plan_id: str) -> dict[str, Any]:
    """Check whether an applied plan actually repaired what it targeted.

    ``verification.verdict`` is ``repaired``, ``partially_repaired``, ``not_repaired``,
    ``new_problems_revealed`` (a stop moved to a later event or a new one appeared),
    ``not_reevaluated`` (no processing pass has covered the change yet: call again later) or
    ``not_applied``. It is read from the buckets' processing stops, never from issue states
    or job completion: a resolved or dismissed issue does not mean repaired data.
    """
    return await asyncio.to_thread(accounting.verify_remediation_plan, plan_id=plan_id)


@register_tool(name='get_remediation_task')
async def get_remediation_task(task_id: int) -> dict[str, Any]:
    """Check on a ``preview_remediation`` or ``apply_remediation`` that was still running.

    Those tools return a ``still_running`` error with a ``task_id`` when the backend needs
    longer than they wait. Call this with it: while the task runs the same error comes back,
    and once it finished you get the result the original tool would have returned. Only tasks
    these tools started can be checked. If settings verification fails, retry the same task
    after reconnecting. Changing users or privacy modes clears previous tasks.
    """
    return await asyncio.to_thread(accounting.get_remediation_task, task_id=task_id)


@register_tool(name='cancel_remediation_task')
async def cancel_remediation_task(task_id: int) -> dict[str, Any]:
    """Cancel a ``preview_remediation`` or ``apply_remediation`` that is still running.

    Cancelling an apply stops it between transactions. Transactions already redecoded stay
    redecoded, and the plan is marked ``partially_applied`` (or ``cancelled`` when nothing was
    applied); ``verify_remediation`` still judges what was applied once rotki reprocesses it.
    Only tasks these tools started can be cancelled.
    """
    return await asyncio.to_thread(accounting.cancel_remediation_task, task_id=task_id)


@register_tool(name='reconcile_balance_interval')
async def reconcile_balance_interval(
        bucket_ref: str,
        from_block: int | str,
        to_block: int | str,
        segments: int = 1,
) -> dict[str, Any]:
    """Compare wallet replay and archive changes between two end-of-block checkpoints.

    Use a native or ERC20 wallet bucket and two increasing block numbers (block references in
    strict mode). Request 1-8 segments to see a discrepancy grow or recover. Local cutoffs
    use timestamps. Missing balances stay null. Matching samples can miss transient errors.
    Narrow a suspect interval, then verify individual blocks.
    """
    return await asyncio.to_thread(
        accounting.reconcile_balance_interval, bucket_ref, from_block, to_block, segments,
    )
