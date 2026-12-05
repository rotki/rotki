import { get } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { IssueState } from '@/modules/history/data-issues/constants';
import { useDataIssuesSummary } from '@/modules/history/data-issues/use-data-issues-summary';

const listIssues = vi.fn();

vi.mock('@/modules/history/data-issues/api/use-data-issues-api', () => ({
  useDataIssuesApi: (): Record<string, unknown> => ({
    listIssues,
  }),
}));

const FOUND_PER_STATE: Record<string, number> = {
  [IssueState.OPEN]: 3,
  [IssueState.AUTO_REMEDIATING]: 2,
  [IssueState.UNRESOLVED]: 5,
};
const BASELINE = 20;
const CONFIRMED = 4;

describe('useDataIssuesSummary', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    listIssues.mockImplementation(async ({ manualOnly, state }: { manualOnly?: boolean; state?: IssueState[] }) => {
      if (manualOnly)
        return { ok: true, value: { found: CONFIRMED } };
      let found = 0;
      if (state?.length === Object.values(IssueState).length)
        found = BASELINE;
      else if (state)
        found = FOUND_PER_STATE[state[0]] ?? 0;
      return { ok: true, value: { found } };
    });
  });

  it('should aggregate per-state counts, confirmed count, and the baseline total into the store', async () => {
    const { baselineTotal, confirmedCount, counts, refreshSummary } = useDataIssuesSummary();

    await refreshSummary();

    expect(get(counts)[IssueState.OPEN]).toBe(3);
    expect(get(counts)[IssueState.AUTO_REMEDIATING]).toBe(2);
    expect(get(counts)[IssueState.UNRESOLVED]).toBe(5);
    expect(get(counts)[IssueState.RESOLVED]).toBe(0);
    expect(get(counts)[IssueState.DISMISSED]).toBe(0);
    expect(get(baselineTotal)).toBe(BASELINE);
    expect(get(confirmedCount)).toBe(CONFIRMED);
  });

  it('should expose actionableCount as open + unresolved only', async () => {
    const { actionableCount, refreshSummary } = useDataIssuesSummary();

    await refreshSummary();

    expect(get(actionableCount)).toBe(8);
  });

  it('should keep the previous counts and mark the summary failed when a query fails', async () => {
    const { baselineTotal, counts, refreshSummary, summaryFailed } = useDataIssuesSummary();
    await refreshSummary();

    listIssues.mockResolvedValueOnce({ error: { cause: new TypeError('fetch failed'), message: 'fetch failed', type: 'network' }, ok: false });
    await refreshSummary();

    expect(get(counts)[IssueState.OPEN]).toBe(3);
    expect(get(baselineTotal)).toBe(BASELINE);
    expect(get(summaryFailed)).toBe(true);
  });

  it('should leave the summary untouched when a query is cancelled', async () => {
    const { counts, refreshSummary, summaryFailed } = useDataIssuesSummary();
    await refreshSummary();

    listIssues.mockResolvedValueOnce({ error: { cause: new RequestCancelledError('All requests cancelled'), message: 'All requests cancelled', type: 'network' }, ok: false });
    await refreshSummary();

    expect(get(counts)[IssueState.OPEN]).toBe(3);
    expect(get(summaryFailed)).toBe(false);
  });

  it('should clear the failure once a refresh succeeds', async () => {
    const { refreshSummary, summaryFailed } = useDataIssuesSummary();
    listIssues.mockResolvedValueOnce({ error: { cause: new TypeError('fetch failed'), message: 'fetch failed', type: 'network' }, ok: false });
    await refreshSummary();
    expect(get(summaryFailed)).toBe(true);

    await refreshSummary();

    expect(get(summaryFailed)).toBe(false);
  });

  it('should run a refresh asked for during a flight once more after it, so it settles with fresh counts', async () => {
    const { counts, refreshSummary } = useDataIssuesSummary();
    let openNow = 3;
    let releaseFirst: () => void = () => {};
    let gate = new Promise<void>((resolve) => {
      releaseFirst = resolve;
    });
    listIssues.mockImplementation(async ({ manualOnly, state }: { manualOnly?: boolean; state?: IssueState[] }) => {
      const seen = openNow;
      await gate;
      if (manualOnly)
        return { ok: true, value: { found: CONFIRMED } };
      if (state?.length === Object.values(IssueState).length)
        return { ok: true, value: { found: BASELINE } };
      if (state?.[0] === IssueState.OPEN)
        return { ok: true, value: { found: seen } };
      return { ok: true, value: { found: state ? FOUND_PER_STATE[state[0]] ?? 0 : 0 } };
    });

    const first = refreshSummary();
    // An issue is resolved while the first flight is out: the refresh asked for after it must see that.
    openNow = 2;
    const second = refreshSummary();
    gate = Promise.resolve();
    releaseFirst();
    await second;

    expect(listIssues).toHaveBeenCalledTimes(10);
    expect(get(counts)[IssueState.OPEN]).toBe(2);
    await first;
  });

  it('should share one follow-up between every refresh asked for during the same flight', async () => {
    const { refreshSummary } = useDataIssuesSummary();

    await Promise.all([refreshSummary(), refreshSummary(), refreshSummary(), refreshSummary()]);

    expect(listIssues).toHaveBeenCalledTimes(10);
  });

  it('should drop a refresh still out when the session ends, without storing its counts', async () => {
    const { counts, refreshSummary } = useDataIssuesSummary();
    let releaseOld: () => void = () => {};
    const oldFlight = new Promise<void>((resolve) => {
      releaseOld = resolve;
    });
    const respond = listIssues.getMockImplementation();
    listIssues.mockImplementation(async (query: { manualOnly?: boolean; state?: IssueState[] }) => {
      await oldFlight;
      return respond?.(query);
    });
    const old = refreshSummary();

    endSession();
    beginSession();
    listIssues.mockClear();
    listIssues.mockImplementation(async () => ({ ok: true, value: { found: 7 } }));
    await refreshSummary();

    expect(listIssues).toHaveBeenCalledTimes(5);
    expect(get(counts)[IssueState.OPEN]).toBe(7);

    releaseOld();
    await old;
    expect(get(counts)[IssueState.OPEN]).toBe(7);
  });
});
