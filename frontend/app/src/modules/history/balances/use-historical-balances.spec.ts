import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { err, ok, type Result } from 'plainfp/result';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { Cancelled, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import {
  costBasisReprocessingActivity,
  historicalBalancesActivity,
} from '@/modules/history/balances/historical-balances.activity';
import { useHistoricalBalances } from '@/modules/history/balances/use-historical-balances';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';

const runTaskMock = vi.fn();
const processHistoricalBalancesMock = vi.fn(async () => ({ taskId: 1 }));
const reprocessCostBasisMock = vi.fn(async () => ({ taskId: 2 }));

vi.mock('@/modules/core/tasks/use-task-handler', async (importOriginal) => {
  const actual = await importOriginal<Record<string, unknown>>();
  return {
    ...actual,
    useTaskHandler: vi.fn(() => ({
      runTask: async (taskFn: () => Promise<unknown>, ...rest: unknown[]): Promise<unknown> => {
        await taskFn();
        return runTaskMock(taskFn, ...rest);
      },
    })),
  };
});

vi.mock('@/modules/balances/api/use-historical-balances-api', () => ({
  useHistoricalBalancesApi: vi.fn(() => ({
    processHistoricalBalances: processHistoricalBalancesMock,
    reprocessCostBasis: reprocessCostBasisMock,
  })),
}));

describe('useHistoricalBalances', () => {
  let trigger: ReturnType<typeof useHistoricalBalances>['triggerHistoricalBalancesProcessing'];
  let triggerCostBasis: ReturnType<typeof useHistoricalBalances>['triggerCostBasisReprocessing'];

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    vi.stubEnv('VITE_ACCOUNTING_UPDATE', 'true');
    ({
      triggerCostBasisReprocessing: triggerCostBasis,
      triggerHistoricalBalancesProcessing: trigger,
    } = useHistoricalBalances());
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('should process historical balances through the orchestrator', async () => {
    runTaskMock.mockResolvedValue(ok(true));

    await expect(trigger()).resolves.toBe(true);

    expect(processHistoricalBalancesMock).toHaveBeenCalledOnce();
  });

  it('should report when the backend could not start processing', async () => {
    runTaskMock.mockResolvedValue(ok(false));

    await expect(trigger()).resolves.toBe(false);
  });

  it('should do nothing when the accounting update flag is off', async () => {
    vi.stubEnv('VITE_ACCOUNTING_UPDATE', '');
    runTaskMock.mockResolvedValue(ok(true));

    await expect(trigger()).resolves.toBe(false);

    expect(processHistoricalBalancesMock).not.toHaveBeenCalled();
  });

  it('should rethrow an actionable processing failure', async () => {
    runTaskMock.mockResolvedValue(err(TaskFailed({ cause: new Error('boom'), message: 'boom' })));

    await expect(trigger()).rejects.toThrow('boom');
  });

  it('should stay quiet when the task is cancelled', async () => {
    runTaskMock.mockResolvedValue(err(Cancelled({ message: 'cancelled' })));

    await expect(trigger()).resolves.toBe(false);
  });

  it('should reprocess cost basis as a distinct non-rerunnable activity with its own subtitle', async () => {
    runTaskMock.mockResolvedValue(ok(true));

    await expect(triggerCostBasis()).resolves.toBe(true);

    expect(reprocessCostBasisMock).toHaveBeenCalledOnce();
    expect(processHistoricalBalancesMock).not.toHaveBeenCalled();

    const activity = get(useTaskOrchestrator().activities).find(
      item => item.id === costBasisReprocessingActivity.id(),
    );
    expect(activity).toBeDefined();
    expect(activity?.rerunnable).toBe(false);
    expect(activity?.subtitle).toEqual({ key: 'task_center.activity.historical_balances.cost_basis' });
  });

  it('should not deduplicate cost basis reprocessing against an in-flight historical balances trigger', async () => {
    let resolveProcessing!: (value: Result<boolean, TaskError>) => void;
    runTaskMock
      .mockImplementationOnce(async () => new Promise<Result<boolean, TaskError>>((resolve) => {
        resolveProcessing = resolve;
      }))
      .mockResolvedValueOnce(ok(true));

    const processingPromise = trigger();
    await vi.waitFor(() => {
      expect(processHistoricalBalancesMock).toHaveBeenCalledOnce();
    });

    await expect(triggerCostBasis()).resolves.toBe(true);
    expect(reprocessCostBasisMock).toHaveBeenCalledOnce();

    resolveProcessing(ok(true));
    await expect(processingPromise).resolves.toBe(true);

    const processingActivity = get(useTaskOrchestrator().activities).find(
      item => item.id === historicalBalancesActivity.id(),
    );
    expect(processingActivity?.rerunnable).toBe(true);
    expect(processingActivity?.subtitle).toEqual({ key: 'task_center.activity.historical_balances.processing' });
  });
});
