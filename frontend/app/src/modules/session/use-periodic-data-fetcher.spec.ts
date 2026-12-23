import type { PeriodicClientQueryResult } from '@/modules/session/types';
import { get, set } from '@vueuse/shared';
import { FetchError } from 'ofetch';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import '@test/i18n';

const mockFetchPeriodicData = vi.fn();
const mockNotifyFailure = vi.fn();

vi.mock('@/modules/session/api/use-session-api', () => ({
  useSessionApi: vi.fn(() => ({
    fetchPeriodicData: mockFetchPeriodicData,
  })),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: vi.fn(() => ({
    notifyFailure: mockNotifyFailure,
  })),
}));

const mockResync = vi.fn();
const mockSyncCostBasisStalled = vi.fn();

vi.mock('@/modules/task-center/background/use-background-tasks', () => ({
  useBackgroundTasks: vi.fn(() => ({
    resync: mockResync,
    syncCostBasisStalled: mockSyncCostBasisStalled,
  })),
}));

vi.mock('@shared/utils', () => ({
  backoff: vi.fn(async (_retries: number, fn: () => Promise<unknown>): Promise<unknown> => fn()),
}));

describe('usePeriodicDataFetcher', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  async function importModule(): Promise<typeof import('./use-periodic-data-fetcher')> {
    return import('./use-periodic-data-fetcher');
  }

  it('should update store with fetched periodic data', async () => {
    const result: PeriodicClientQueryResult = {
      connectedNodes: { eth: ['node1'] },
      coolingDownNodes: { eth: ['node3'] },
      failedToConnect: { bsc: ['node2'] },
      lastBalanceSave: 1234,
      lastDataUploadTs: 5678,
      runningTasks: [{ id: 1, kind: 'db_upload', name: 'Upload data to server', startedAt: 1200, subject: {} }],
    };
    mockFetchPeriodicData.mockResolvedValue(result);

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    const store = useSessionMetadataStore();
    expect(get(store.lastBalanceSave)).toBe(1234);
    expect(get(store.lastDataUpload)).toBe(5678);
    expect(get(store.connectedNodes)).toEqual({ eth: ['node1'] });
    expect(get(store.coolingDownNodes)).toEqual({ eth: ['node3'] });
    expect(get(store.failedToConnect)).toEqual({ bsc: ['node2'] });
  });

  it('should resync the background tasks with the running list and when it was requested', async () => {
    vi.useFakeTimers({ now: 5_000 });
    const runningTasks = [{ id: 1, kind: 'db_upload', name: 'Upload data to server', startedAt: 1, subject: {} }];
    mockFetchPeriodicData.mockResolvedValue({ connectedNodes: {}, lastBalanceSave: 0, lastDataUploadTs: 0, runningTasks });

    const { usePeriodicDataFetcher } = await importModule();
    await usePeriodicDataFetcher().check();
    vi.useRealTimers();

    expect(mockResync).toHaveBeenCalledWith(runningTasks, 5_000);
    expect(mockSyncCostBasisStalled).toHaveBeenCalledWith(undefined);
  });

  it('should forward persisted costBasisStalled state to useBackgroundTasks', async () => {
    const costBasisStalled = { reason: 'rate_limited', since: 1_700_000_000 };
    mockFetchPeriodicData.mockResolvedValue({
      connectedNodes: {},
      costBasisStalled,
      lastBalanceSave: 0,
      lastDataUploadTs: 0,
      runningTasks: [],
    });

    const { usePeriodicDataFetcher } = await importModule();
    await usePeriodicDataFetcher().check();

    expect(mockSyncCostBasisStalled).toHaveBeenCalledWith(costBasisStalled);
  });

  it('should store the backup failure streak and clear it once the backend omits it', async () => {
    const premiumBackupFailure = { reason: 'server_error', since: 1_700_000_000 };
    const base = { connectedNodes: {}, lastBalanceSave: 0, lastDataUploadTs: 0, runningTasks: [] };
    mockFetchPeriodicData.mockResolvedValue({ ...base, premiumBackupFailure });

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    const store = useSessionMetadataStore();
    expect(store.backupFailure).toEqual(premiumBackupFailure);

    mockFetchPeriodicData.mockResolvedValue(base);
    await check();

    expect(store.backupFailure).toBeUndefined();
  });

  it('should skip update when result is empty (user not logged in)', async () => {
    mockFetchPeriodicData.mockResolvedValue({});

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    const store = useSessionMetadataStore();
    expect(get(store.lastBalanceSave)).toBe(0);
    expect(get(store.lastDataUpload)).toBe(0);
  });

  it('should clear optional node state maps when backend omits them', async () => {
    const store = useSessionMetadataStore();
    const { coolingDownNodes, failedToConnect } = storeToRefs(store);
    set(coolingDownNodes, { eth: ['cooling'] });
    set(failedToConnect, { eth: ['failed'] });

    const result: PeriodicClientQueryResult = {
      connectedNodes: {},
      lastBalanceSave: 1234,
      lastDataUploadTs: 9999,
      runningTasks: [],
    };
    mockFetchPeriodicData.mockResolvedValue(result);

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    expect(get(store.coolingDownNodes)).toEqual({});
    expect(get(store.failedToConnect)).toEqual({});
  });

  it('should notify error on fetch failure', async () => {
    mockFetchPeriodicData.mockRejectedValue(new Error('network error'));

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    expect(mockNotifyFailure).toHaveBeenCalledOnce();
  });

  it('should name an unreachable backend in words rather than show the raw request line', async () => {
    const rawRequestLine = '[GET] "http://127.0.0.1/api/1/periodic": <no response> fetch failed';
    mockFetchPeriodicData.mockRejectedValue(new FetchError(rawRequestLine));

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();
    await check();

    const [, message] = mockNotifyFailure.mock.calls[0];
    expect(message).toContain('common.backend_unreachable');
    expect(message).not.toContain('<no response>');
  });

  it('should prevent concurrent executions', async () => {
    let resolveFirst: (value: PeriodicClientQueryResult) => void;
    const firstPromise = new Promise<PeriodicClientQueryResult>((resolve) => {
      resolveFirst = resolve;
    });
    mockFetchPeriodicData.mockReturnValueOnce(firstPromise);

    const { usePeriodicDataFetcher } = await importModule();
    const { check } = usePeriodicDataFetcher();

    const call1 = check();
    const call2 = check();

    resolveFirst!({
      connectedNodes: {},
      lastBalanceSave: 100,
      lastDataUploadTs: 200,
      runningTasks: [],
    });

    await Promise.all([call1, call2]);

    expect(mockFetchPeriodicData).toHaveBeenCalledOnce();
  });
});
