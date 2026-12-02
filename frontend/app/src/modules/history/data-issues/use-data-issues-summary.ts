import type { Ref } from 'vue';
import { storeToRefs } from 'pinia';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { captureSession, onSessionEnd } from '@/modules/core/session/session-lifecycle';
import { useDataIssuesApi } from '@/modules/history/data-issues/api/use-data-issues-api';
import { IssueState } from '@/modules/history/data-issues/constants';
import { emptyCounts, type StateCounts, useDataIssuesInboxStore } from '@/modules/history/data-issues/use-data-issues-inbox-store';

/** An issue count, or why there is none. */
type Count = number | 'failed' | 'cancelled';

function isCounted(count: Count): count is number {
  return typeof count === 'number';
}

interface UseDataIssuesSummaryReturn {
  counts: Ref<StateCounts>;
  baselineTotal: Ref<number>;
  confirmedCount: Ref<number>;
  /** The last refresh failed, so `counts` are stale and a 0 does not mean all clear. */
  summaryFailed: Ref<boolean>;
  actionableCount: Ref<number>;
  refreshSummary: () => Promise<void>;
  dismissInlinePanels: () => void;
}

/** The refresh whose requests are out, if any. */
let inFlightSummary: Promise<void> | undefined;

/** The one refresh that runs after {@link inFlightSummary}, shared by everyone who asked during it. */
let queuedSummary: Promise<void> | undefined;

/**
 * A refresh belongs to the session that started it: what a logout leaves running must not decide
 * whether the next user's first refresh goes out.
 */
onSessionEnd('data-issues-summary', () => {
  inFlightSummary = undefined;
  queuedSummary = undefined;
});

/**
 * Loads the inbox summary counts and writes them into the (sync-only) inbox
 * store. Any consumer can read the shared counts from here and trigger a refresh
 * after an action, keeping the badge and the panel in agreement.
 */
export function useDataIssuesSummary(): UseDataIssuesSummaryReturn {
  const { listIssues } = useDataIssuesApi();
  const store = useDataIssuesInboxStore();
  const { actionableCount, baselineTotal, confirmedCount, counts, summaryFailed } = storeToRefs(store);

  async function countForQuery(query: { manualOnly?: boolean; state?: IssueState[] }): Promise<Count> {
    const result = await listIssues({ limit: 1, offset: 0, ...query });
    if (result.ok)
      return result.value.found;

    return isRequestCancellation(result.error.cause) ? 'cancelled' : 'failed';
  }

  async function countAndStore(): Promise<void> {
    const sameSession = captureSession();
    const results = await Promise.all([
      countForQuery({ state: [IssueState.OPEN] }),
      countForQuery({ state: [IssueState.AUTO_REMEDIATING] }),
      countForQuery({ state: [IssueState.UNRESOLVED] }),
      countForQuery({ state: Object.values(IssueState) }),
      countForQuery({ manualOnly: true }),
    ]);
    if (!sameSession())
      return;

    const [open, remediating, unresolved, baseline, confirmed] = results;
    if (!isCounted(open) || !isCounted(remediating) || !isCounted(unresolved) || !isCounted(baseline) || !isCounted(confirmed)) {
      if (results.includes('failed'))
        store.markSummaryFailed();
      return;
    }

    store.setSummary({
      ...emptyCounts(),
      [IssueState.OPEN]: open,
      [IssueState.AUTO_REMEDIATING]: remediating,
      [IssueState.UNRESOLVED]: unresolved,
    }, baseline, confirmed);
  }

  /**
   * Counts the issues per summary state and stores them.
   *
   * @remarks
   * The counts are only replaced when every request succeeded. A failed count would read as 0,
   * which the page shows as "all clear", so a failure keeps the previous counts and marks the
   * summary as failed. A cancellation says nothing about the inbox and changes nothing.
   *
   * A refresh asked for while another is out may follow a change that one did not see, so it does
   * not settle with that one's counts: it runs once more after it. Everyone who asks during the
   * same flight shares that one follow-up, so a burst of reloads still costs two batches at most.
   */
  const refreshSummary = async (): Promise<void> => {
    if (inFlightSummary) {
      const current = inFlightSummary;
      queuedSummary ??= (async (): Promise<void> => {
        await current;
        queuedSummary = undefined;
        await refreshSummary();
      })();
      return queuedSummary;
    }

    const run = countAndStore().finally(() => {
      if (inFlightSummary === run)
        inFlightSummary = undefined;
    });
    inFlightSummary = run;
    return run;
  };

  return {
    actionableCount,
    baselineTotal,
    confirmedCount,
    counts,
    dismissInlinePanels: store.dismissInlinePanels,
    refreshSummary,
    summaryFailed,
  };
}
