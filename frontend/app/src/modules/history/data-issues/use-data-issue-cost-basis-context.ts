import type {
  CostBasisBalanceStop,
  DataIssue,
  MissingCostBasisContext,
  MissingCostBasisGroup,
} from '@/modules/history/data-issues/schemas';
import { IssueKind } from '@/modules/history/data-issues/constants';

export type CostBasisLeadKind = 'balance_mismatch' | 'balance_stop' | 'first_shortfall' | 'self';

type ContextEvidence = Pick<MissingCostBasisContext, 'balanceMismatch' | 'balanceStop' | 'firstShortfall'>;

/**
 * Returns the bucket's negative-balance processing stop when it occurred at or before the
 * earliest cost-basis shortfall and can therefore explain it.
 */
export function effectiveBalanceStop(context: ContextEvidence): CostBasisBalanceStop | undefined {
  const stop = context.balanceStop;
  if (!stop || stop.timestamp > context.firstShortfall.timestamp)
    return undefined;
  return stop;
}

/**
 * Picks the primary investigation anchor for a cost-basis group or individual issue.
 *
 * @param context - bucket-level evidence attached by the backend
 * @param currentIssueId - when inspecting a single issue, its ID so self-references resolve to `'self'`
 */
export function costBasisLeadKind(context: ContextEvidence, currentIssueId?: number): CostBasisLeadKind {
  if (effectiveBalanceStop(context))
    return 'balance_stop';
  if (currentIssueId !== undefined && context.firstShortfall.issueId !== currentIssueId)
    return 'first_shortfall';
  if (context.balanceMismatch)
    return 'balance_mismatch';
  if (currentIssueId === undefined)
    return 'first_shortfall';
  return 'self';
}

/** Whether a single issue sits downstream of an earlier balance stop or earlier shortfall. */
export function isDownstreamCostBasisIssue(
  issue: Pick<DataIssue, 'id' | 'kind' | 'missingCostBasisContext'>,
): boolean {
  if (issue.kind !== IssueKind.MISSING_COST_BASIS || !issue.missingCostBasisContext)
    return false;
  const lead = costBasisLeadKind(issue.missingCostBasisContext, issue.id);
  return lead === 'balance_stop' || lead === 'first_shortfall';
}

/**
 * Inclusive upper bound (ms) for balance-divergence binary search.
 *
 * @remarks
 * On a cascading `missing_cost_basis` issue (e.g. a 2026 gas fee caused by a 2024 stop), searching
 * through the earliest applicable stop or shortfall pinpoints where balances first diverged instead
 * of checking a later timestamp whose checkpoints were never written.
 */
export function costBasisDivergenceTimestamp(
  issue: Pick<DataIssue, 'kind' | 'missingCostBasisContext' | 'tsEnd'>,
): number {
  if (issue.kind !== IssueKind.MISSING_COST_BASIS || !issue.missingCostBasisContext)
    return issue.tsEnd;
  const stop = effectiveBalanceStop(issue.missingCostBasisContext);
  return stop ? stop.timestamp : issue.missingCostBasisContext.firstShortfall.timestamp;
}

/** Stable identifier for one bucket group row in `DataIssueCostBasisGroups`. */
export function costBasisGroupKey(
  group: Pick<MissingCostBasisGroup, 'asset' | 'location' | 'locationLabel' | 'protocol'>,
): string {
  return `${group.location}:${group.locationLabel ?? ''}:${group.protocol ?? ''}:${group.asset}`;
}

/**
 * Returns the issue ID that opens the primary investigation target for a group or issue, or
 * `undefined` when the stop's issue was dismissed/deleted or the issue is already the target.
 */
export function costBasisTargetIssueId(context: ContextEvidence, currentIssueId?: number): number | undefined {
  const lead = costBasisLeadKind(context, currentIssueId);
  if (lead === 'balance_stop')
    return effectiveBalanceStop(context)?.issueId ?? undefined;
  if (lead === 'balance_mismatch')
    return context.balanceMismatch?.issueId;
  if (lead === 'first_shortfall')
    return context.firstShortfall.issueId;
  return undefined;
}
