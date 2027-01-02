import { withSetup } from '@test/utils/with-setup';
import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { RequestCancelledError } from '@/modules/core/api/request-queue/errors';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { type AccountingHealth, AccountingHealthStatus } from '@/modules/history/data-issues/schemas';
import { useDataIssuesHealth } from '@/modules/history/data-issues/use-data-issues-health';

const getAccountingHealth = vi.fn();
const triggerHistoricalBalancesProcessing = vi.fn<() => Promise<boolean>>();

vi.mock('@/modules/history/data-issues/api/use-data-issues-api', () => ({
  useDataIssuesApi: (): Record<string, unknown> => ({
    getAccountingHealth,
  }),
}));

vi.mock('@/modules/history/balances/use-historical-balances', () => ({
  useHistoricalBalances: (): Record<string, unknown> => ({
    triggerHistoricalBalancesProcessing,
  }),
}));

function healthSnapshot(overrides: Partial<AccountingHealth> = {}): AccountingHealth {
  return {
    featureEnabled: true,
    pendingDecoding: { total: 0 },
    processing: {
      active: false,
      hasUnprocessedEvents: false,
      lastProcessingTsS: 1710000000,
      staleFromTsMs: null,
    },
    status: AccountingHealthStatus.HEALTHY,
    ...overrides,
  };
}

describe('useDataIssuesHealth', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    beginSession();
    vi.clearAllMocks();
    getAccountingHealth.mockResolvedValue(ok(healthSnapshot()));
    triggerHistoricalBalancesProcessing.mockResolvedValue(true);
  });

  afterEach(() => {
    endSession();
  });

  it('should not affirm health before the first health check settles', () => {
    const { result } = withSetup(() => useDataIssuesHealth());

    expect(get(result.isHealthCurrent)).toBe(false);
    expect(get(result.isWaitingForProcessing)).toBe(false);
    expect(get(result.hasCompletedFirstPass)).toBe(false);
  });

  it('should withhold all clear for issues outside the inbox and count only open rows for the profile', async () => {
    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      issues: {
        counts: [{ count: 1, state: 'open' }, { count: 2, state: 'open' }, { count: 4, state: 'unresolved' }],
        openTotal: 7,
      },
    })));
    const { result } = withSetup(() => useDataIssuesHealth());

    await result.refreshHealth();

    expect(get(result.isHealthCurrent)).toBe(false);
    expect(get(result.isWaitingForProcessing)).toBe(false);
    expect(get(result.profileOpen)).toBe(3);

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({ issues: { counts: [], openTotal: 0 } })));
    await result.refreshHealth();

    expect(get(result.isHealthCurrent)).toBe(true);
    expect(get(result.profileOpen)).toBe(0);
  });

  it('should report waiting for processing before the first pass completes', async () => {
    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      processing: {
        active: false,
        hasUnprocessedEvents: true,
        lastProcessingTsS: null,
        staleFromTsMs: 0,
      },
      status: AccountingHealthStatus.UNPROCESSED,
    })));
    const { result } = withSetup(() => useDataIssuesHealth());

    await result.refreshHealth();

    expect(get(result.isHealthCurrent)).toBe(false);
    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.hasCompletedFirstPass)).toBe(false);
    expect(get(result.isProcessingActive)).toBe(false);
  });

  it('should report active processing while a backend or websocket pass runs', async () => {
    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      processing: {
        active: true,
        hasUnprocessedEvents: true,
        lastProcessingTsS: null,
        staleFromTsMs: 0,
      },
      status: AccountingHealthStatus.UNPROCESSED,
    })));
    const { result } = withSetup(() => useDataIssuesHealth());

    await result.refreshHealth();

    expect(get(result.isProcessingActive)).toBe(true);
    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.isHealthCurrent)).toBe(false);

    const processingStore = useHistoricalBalanceProcessingStore();
    processingStore.notifyHistoricalBalanceProcessingProgressed(
      HistoricalBalanceProcessingPhase.BALANCES,
      { current: 50, total: 200 },
    );

    expect(get(result.processingPhase)).toBe(HistoricalBalanceProcessingPhase.BALANCES);
    expect(get(result.processingProgress)).toStrictEqual({ current: 50, total: 200 });
  });

  it('should not affirm health while a later refresh pass is pending or transactions await decoding', async () => {
    const { result } = withSetup(() => useDataIssuesHealth());

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      processing: {
        active: false,
        hasUnprocessedEvents: true,
        lastProcessingTsS: 1710000000,
        staleFromTsMs: 1710000500000,
      },
      status: AccountingHealthStatus.PROCESSING_PENDING,
    })));
    await result.refreshHealth();

    expect(get(result.hasCompletedFirstPass)).toBe(true);
    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.isHealthCurrent)).toBe(false);

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      pendingDecoding: { total: 41 },
      status: AccountingHealthStatus.UNVERIFIED,
    })));
    await result.refreshHealth();

    expect(get(result.pendingDecodingCount)).toBe(41);
    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.isHealthCurrent)).toBe(false);
  });

  it('should offer processing after price edits even when an unrelated balance mismatch takes precedence', async () => {
    const { result } = withSetup(() => useDataIssuesHealth());
    const processing = { active: false, hasUnprocessedEvents: false, lastProcessingTsS: 1710000000, staleFromTsMs: null };
    const status = AccountingHealthStatus.MISMATCH;
    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({ processing: { ...processing, costBasisPending: true }, status })));
    await result.refreshHealth();

    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.processingStatus).costBasisPending).toBe(true);
    await result.processNow();
    expect(triggerHistoricalBalancesProcessing).toHaveBeenCalledOnce();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({ processing: { ...processing, costBasisPending: false }, status })));
    await result.refreshHealth();

    expect(get(result.isWaitingForProcessing)).toBe(false);
    expect(get(result.isHealthCurrent)).toBe(false);
  });

  it.each([
    AccountingHealthStatus.UNVERIFIED,
    AccountingHealthStatus.BLOCKED,
    AccountingHealthStatus.MISMATCH,
    AccountingHealthStatus.OBSERVED_ONLY_MISMATCH,
  ])('should keep a processed but %s inbox neutral', async (status) => {
    const { result } = withSetup(() => useDataIssuesHealth());

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      status,
    })));
    await result.refreshHealth();

    expect(get(result.hasCompletedFirstPass)).toBe(true);
    expect(get(result.isWaitingForProcessing)).toBe(false);
    expect(get(result.isHealthCurrent)).toBe(false);

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot({
      status: AccountingHealthStatus.HEALTHY,
    })));
    await result.refreshHealth();

    expect(get(result.isHealthCurrent)).toBe(true);
  });

  it('should stay waiting with the failure reason when starting processing fails and clear once a later pass completes', async () => {
    getAccountingHealth.mockResolvedValue(ok(healthSnapshot({
      processing: {
        active: false,
        hasUnprocessedEvents: true,
        lastProcessingTsS: null,
        staleFromTsMs: 0,
      },
      status: AccountingHealthStatus.UNPROCESSED,
    })));
    triggerHistoricalBalancesProcessing.mockRejectedValueOnce(new Error('backend locked'));
    const { result } = withSetup(() => useDataIssuesHealth());
    await result.refreshHealth();

    await result.processNow();

    expect(get(result.isProcessingActive)).toBe(false);
    expect(get(result.processingHasFailed)).toBe(true);
    expect(get(result.processingFailure)).toBe('backend locked');
    expect(get(result.isHealthCurrent)).toBe(false);
    expect(get(result.isWaitingForProcessing)).toBe(true);

    const processingStore = useHistoricalBalanceProcessingStore();
    processingStore.notifyHistoricalBalanceProcessingCompleted();
    await nextTick();

    getAccountingHealth.mockResolvedValueOnce(ok(healthSnapshot()));
    await result.refreshHealth();

    expect(get(result.processingHasFailed)).toBe(false);
    expect(get(result.processingFailure)).toBeUndefined();
    expect(get(result.isHealthCurrent)).toBe(true);
  });

  it('should stop active state and block health affirmation when a background pass fails', async () => {
    const { result } = withSetup(() => useDataIssuesHealth());
    await result.refreshHealth();
    expect(get(result.isHealthCurrent)).toBe(true);

    await result.processNow();
    expect(get(result.isProcessingActive)).toBe(true);
    expect(get(result.isHealthCurrent)).toBe(false);

    const processingStore = useHistoricalBalanceProcessingStore();
    processingStore.notifyHistoricalBalanceProcessingFailed('sqlite busy');
    await nextTick();

    expect(get(result.isProcessingActive)).toBe(false);
    expect(get(result.processingHasFailed)).toBe(true);
    expect(get(result.processingFailure)).toBe('sqlite busy');
    expect(get(result.isHealthCurrent)).toBe(false);
    expect(get(result.isWaitingForProcessing)).toBe(true);

    triggerHistoricalBalancesProcessing.mockResolvedValueOnce(false);
    await result.processNow();
    expect(get(result.processingNotStarted)).toBe(true);
    expect(get(result.isWaitingForProcessing)).toBe(true);
    expect(get(result.isHealthCurrent)).toBe(false);

    processingStore.notifyHistoricalBalanceProcessingStarted();
    processingStore.notifyHistoricalBalanceProcessingCompleted();
    await nextTick();
    await result.refreshHealth();
    expect(get(result.isHealthCurrent)).toBe(true);
  });

  it('should reject a healthy response requested before the latest completion', async () => {
    const { result } = withSetup(() => useDataIssuesHealth());
    await result.refreshHealth();
    const previous = result.refreshHealth();
    useHistoricalBalanceProcessingStore().notifyHistoricalBalanceProcessingCompleted();
    await previous;
    expect(get(result.isHealthCurrent)).toBe(false);

    getAccountingHealth.mockResolvedValueOnce(err({
      cause: new RequestCancelledError('cancelled'),
      message: 'cancelled',
      type: 'network',
    }));
    await result.refreshHealth();
    expect(get(result.isHealthCurrent)).toBe(false);
    await result.refreshHealth();
    expect(get(result.isHealthCurrent)).toBe(true);
  });

  it('should report not-started when the backend declines to start processing', async () => {
    triggerHistoricalBalancesProcessing.mockResolvedValueOnce(false);
    const { result } = withSetup(() => useDataIssuesHealth());

    await result.processNow();

    expect(get(result.isProcessingActive)).toBe(false);
    expect(get(result.processingNotStarted)).toBe(true);
    expect(get(result.processingHasFailed)).toBe(false);
  });

  it('should refuse to affirm health when the health check fails and ignore cancellations', async () => {
    const { result } = withSetup(() => useDataIssuesHealth());
    await result.refreshHealth();
    expect(get(result.isHealthCurrent)).toBe(true);

    getAccountingHealth.mockResolvedValueOnce(err({
      cause: new RequestCancelledError('cancelled'),
      message: 'cancelled',
      type: 'network',
    }));
    await result.refreshHealth();
    expect(get(result.healthFailed)).toBe(false);
    expect(get(result.isHealthCurrent)).toBe(true);

    getAccountingHealth.mockResolvedValueOnce(err({
      cause: new TypeError('network down'),
      message: 'network down',
      type: 'network',
    }));
    await result.refreshHealth();
    expect(get(result.healthFailed)).toBe(true);
    expect(get(result.healthError)?.message).toBe('network down');
    expect(get(result.isHealthCurrent)).toBe(false);
  });

  it('should drop an in-flight health response from an ended session and coalesce concurrent refreshes', async () => {
    let releaseOld: () => void = () => {};
    const oldGate = new Promise<void>((resolve) => {
      releaseOld = resolve;
    });
    getAccountingHealth.mockImplementationOnce(async () => {
      await oldGate;
      return ok(healthSnapshot({ status: AccountingHealthStatus.HEALTHY }));
    });
    const { result } = withSetup(() => useDataIssuesHealth());
    const oldRefresh = result.refreshHealth();

    endSession();
    beginSession();
    getAccountingHealth.mockClear();
    getAccountingHealth.mockResolvedValue(ok(healthSnapshot({
      processing: {
        active: false,
        hasUnprocessedEvents: true,
        lastProcessingTsS: null,
        staleFromTsMs: 0,
      },
      status: AccountingHealthStatus.UNPROCESSED,
    })));

    await Promise.all([result.refreshHealth(), result.refreshHealth(), result.refreshHealth()]);
    expect(getAccountingHealth).toHaveBeenCalledTimes(2);
    expect(get(result.isHealthCurrent)).toBe(false);

    releaseOld();
    await oldRefresh;
    expect(get(result.isHealthCurrent)).toBe(false);
  });
});
