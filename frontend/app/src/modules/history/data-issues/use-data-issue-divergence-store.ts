import type { HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import type { AutoRemediationAttempt, DataIssue } from '@/modules/history/data-issues/schemas';
import { get, set } from '@vueuse/shared';
import { defineStore } from 'pinia';
import { shallowRef } from 'vue';
import { costBasisDivergenceTimestamp } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';

type RunningAction = 'search' | 'repulling';

export type RepullState = 'repulling' | 'empty' | 'updated' | 'failed' | 'pending' | 'unverified';

/**
 * Divergence searches started from a data issue, keyed by {@link dataIssueDivergenceKey}.
 *
 * @remarks
 * The search outlives the drawer that started it, so its result, error and running state live here
 * instead of in the component: reopening the issue, or showing it in the pinned rail, picks up
 * the same search rather than starting over. A new automatic check changes the evidence key,
 * so the pending action belongs to the issue ID across those refreshes.
 */
export const useDataIssueDivergenceStore = defineStore('history/data-issue-divergence', () => {
  const repulls = shallowRef<Map<string, RepullState>>(new Map());
  const results = shallowRef<Map<string, HistoricalBalanceDivergenceResponse>>(new Map());
  const errors = shallowRef<Map<string, string>>(new Map());
  const activeActions = shallowRef<Map<number, RunningAction>>(new Map());

  function setRepull(key: string, action?: RepullState): void {
    const next = new Map(get(repulls));
    if (action)
      next.set(key, action);
    else
      next.delete(key);
    set(repulls, next);
  }

  function setResult(key: string, result: HistoricalBalanceDivergenceResponse | undefined): void {
    const next = new Map(get(results));
    if (result)
      next.set(key, result);
    else
      next.delete(key);
    set(results, next);
  }

  function setActiveAction(issueId: number, action?: RunningAction): void {
    const next = new Map(get(activeActions));
    if (action)
      next.set(issueId, action);
    else
      next.delete(issueId);
    set(activeActions, next);
  }

  function repullState(issue: DataIssue): RepullState | undefined {
    return get(activeActions).get(issue.id) === 'repulling' ? 'repulling' : get(repulls).get(dataIssueDivergenceKey(issue));
  }

  function setError(key: string, error: string | undefined): void {
    const next = new Map(get(errors));
    if (error)
      next.set(key, error);
    else
      next.delete(key);
    set(errors, next);
  }

  return { activeActions, errors, repulls, results, repullState, setActiveAction, setError, setRepull, setResult };
});

/**
 * Keep the search and its mounted component specific to this issue, even when reprocessing
 * creates a new issue for the same wallet, asset and time bound.
 */
export function dataIssueDivergenceKey(
  issue: Pick<DataIssue, 'asset' | 'autoRemediationAttempts' | 'id' | 'kind' | 'location' | 'locationLabel' | 'missingCostBasisContext' | 'tsEnd'>,
): string {
  const effectiveTs = costBasisDivergenceTimestamp(issue);
  const check = latestBalanceCheck(issue);
  if (issue.locationLabel && issue.asset)
    return JSON.stringify([issue.id, issue.location, issue.locationLabel, issue.asset, Math.floor(effectiveTs / 1000), check?.timestamp, check?.outcome]);
  return `${issue.id}:${effectiveTs}`;
}

export function latestBalanceCheck(issue: Pick<DataIssue, 'autoRemediationAttempts'>): AutoRemediationAttempt | undefined {
  return [...issue.autoRemediationAttempts].reverse().find(attempt => attempt.strategy === 'balance_divergence');
}
