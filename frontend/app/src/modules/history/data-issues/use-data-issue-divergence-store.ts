import type { HistoricalBalanceDivergenceResponse } from '@/modules/history/balances/types';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { get, set } from '@vueuse/shared';
import { defineStore } from 'pinia';
import { shallowRef } from 'vue';
import { costBasisDivergenceTimestamp } from '@/modules/history/data-issues/use-data-issue-cost-basis-context';

/**
 * Divergence searches started from a data issue, keyed by {@link dataIssueDivergenceKey}.
 *
 * @remarks
 * The search outlives the drawer that started it, so its result, error and running state live here
 * instead of in the component: reopening the issue, or showing it in the pinned rail, picks up
 * the same search rather than starting over.
 */
export const useDataIssueDivergenceStore = defineStore('history/data-issue-divergence', () => {
  const results = shallowRef<Map<string, HistoricalBalanceDivergenceResponse>>(new Map());
  const errors = shallowRef<Map<string, string>>(new Map());
  const running = shallowRef<Set<string>>(new Set());

  function setResult(key: string, result: HistoricalBalanceDivergenceResponse | undefined): void {
    const next = new Map(get(results));
    if (result)
      next.set(key, result);
    else
      next.delete(key);
    set(results, next);
  }

  function setRunning(key: string, value: boolean): void {
    const next = new Set(get(running));
    if (value)
      next.add(key);
    else
      next.delete(key);
    set(running, next);
  }

  function setError(key: string, error: string | undefined): void {
    const next = new Map(get(errors));
    if (error)
      next.set(key, error);
    else
      next.delete(key);
    set(errors, next);
  }

  return { errors, results, running, setError, setResult, setRunning };
});

/**
 * Keys divergence searches by the effective bucket and upper-bound second so cascading cost-basis
 * issues and their upstream negative-balance issue reuse one archive search result.
 */
export function dataIssueDivergenceKey(
  issue: Pick<DataIssue, 'asset' | 'id' | 'kind' | 'location' | 'locationLabel' | 'missingCostBasisContext' | 'tsEnd'>,
): string {
  const effectiveTs = costBasisDivergenceTimestamp(issue);
  if (issue.locationLabel && issue.asset)
    return JSON.stringify([issue.location, issue.locationLabel, issue.asset, Math.floor(effectiveTs / 1000)]);
  return `${issue.id}:${effectiveTs}`;
}
