import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';
import { createBackgroundTaskStatusHandler } from '@/modules/task-center/background/background-task-status-handler';
import { BackgroundTaskKind, BackgroundTaskStatus, type BackgroundTaskStatusData } from '@/modules/task-center/background/background-task-types';

const onStatus = vi.hoisted(() => vi.fn<(data: BackgroundTaskStatusData) => void>());

vi.mock('@/modules/task-center/background/use-background-tasks', () => ({
  useBackgroundTasks: (): { onStatus: typeof onStatus } => ({ onStatus }),
}));

function makeMessage(overrides: Partial<BackgroundTaskStatusData>): BackgroundTaskStatusData {
  return {
    id: 1,
    kind: BackgroundTaskKind.HISTORICAL_BALANCES,
    name: 'Process historical balances',
    startedAt: 1710000000,
    status: BackgroundTaskStatus.STARTED,
    subject: { operation: 'processing' },
    ...overrides,
  };
}

describe('createBackgroundTaskStatusHandler', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    onStatus.mockReset();
  });

  it('should mirror historical balances lifecycle transitions into the processing store', async () => {
    const handler = createBackgroundTaskStatusHandler();
    const store = useHistoricalBalanceProcessingStore();

    await handler.handle(makeMessage({ status: BackgroundTaskStatus.STARTED }));
    expect(onStatus).toHaveBeenCalledOnce();
    expect(get(store.processingRunning)).toBe(true);
    expect(get(store.processingFailed)).toBe(false);

    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.BALANCES, { current: 10, total: 50 });
    await handler.handle(makeMessage({ error: 'database busy', status: BackgroundTaskStatus.FAILED }));

    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingPhase)).toBeUndefined();
    expect(get(store.processingProgress)).toBeUndefined();
    expect(get(store.processingFailed)).toBe(true);
    expect(get(store.processingError)).toBe('database busy');
    expect(get(store.historicalBalanceProcessingFailed)).toBe(1);

    await handler.handle(makeMessage({ status: BackgroundTaskStatus.STARTED }));
    expect(get(store.processingRunning)).toBe(true);
    expect(get(store.processingFailed)).toBe(false);
    expect(get(store.processingError)).toBeUndefined();

    await handler.handle(makeMessage({ status: BackgroundTaskStatus.CANCELLED }));
    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingFailed)).toBe(false);
  });

  it.each(['Detect current balance mismatches', 'Auto-remediate data issues'])('should keep %s separate from balance processing', async (name) => {
    const handler = createBackgroundTaskStatusHandler();
    const store = useHistoricalBalanceProcessingStore();
    store.notifyHistoricalBalanceProcessingFailed('processing error');
    await handler.handle(makeMessage({ name, subject: {} }));
    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingError)).toBe('processing error');

    store.notifyHistoricalBalanceProcessingStarted();
    await handler.handle(makeMessage({ error: 'unrelated', name, status: BackgroundTaskStatus.FAILED, subject: {} }));
    expect(get(store.processingRunning)).toBe(true);
    expect(get(store.processingFailed)).toBe(false);
    expect(onStatus).toHaveBeenCalledTimes(2);
  });

  it('should ignore unrelated background task kinds for historical balance processing state', async () => {
    const handler = createBackgroundTaskStatusHandler();
    const store = useHistoricalBalanceProcessingStore();

    await handler.handle(makeMessage({ error: 'rpc failed', kind: BackgroundTaskKind.EVM_TRANSACTIONS, status: BackgroundTaskStatus.FAILED }));

    expect(onStatus).toHaveBeenCalledOnce();
    expect(get(store.processingFailed)).toBe(false);
    expect(get(store.historicalBalanceProcessingFailed)).toBe(0);
  });
});
