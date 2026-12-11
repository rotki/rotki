import type { Result } from 'plainfp/result';
import type { BackgroundTask, BackgroundTaskStatusData } from './background-task-types';
import type { TaskError } from '@/modules/core/tasks/task-result';
import type { NativeActivitySpec, TaskOutcome } from '@/modules/task-center/use-native-task';
import { createMock } from '@test/utils/create-mock';
import { flushPromises } from '@vue/test-utils';
import dayjs from 'dayjs';
import { hasTag } from 'plainfp/tagged';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { BACKGROUND_LANE } from '@/modules/task-center/core/orchestrator/spec';
import { ActivityKind } from '@/modules/task-center/core/types';

const { forget, specs, submitTask, updateReason } = vi.hoisted(() => {
  const specs: NativeActivitySpec[] = [];
  return {
    forget: vi.fn(),
    specs,
    submitTask: vi.fn(async (spec: NativeActivitySpec): Promise<TaskOutcome> => {
      specs.push(spec);
      return spec.run(createMock());
    }),
    updateReason: vi.fn(),
  };
});

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): { submitTask: typeof submitTask } => ({ submitTask }),
}));

vi.mock('@/modules/task-center/use-task-orchestrator', () => ({
  useTaskOrchestrator: (): { forget: typeof forget; updateReason: typeof updateReason } => ({ forget, updateReason }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): { getChainName: (chain: string) => string } => ({ getChainName: chain => `chain ${chain}` }),
}));

const transactions: BackgroundTask = {
  id: 7,
  kind: 'evm_transactions',
  name: 'Query ethereum transactions for 0xabc',
  startedAt: 1,
  subject: { address: '0xabc', chain: 'eth' },
};

function status(task: BackgroundTask, update: Pick<BackgroundTaskStatusData, 'status' | 'error'>): BackgroundTaskStatusData {
  return { ...task, ...update };
}

/** The outcome a submitted mirror's run settled with, once it has. */
async function outcomeOf(index: number): Promise<Result<void, TaskError> | undefined> {
  const spec = specs[index];
  assert(spec);
  let settled: Result<void, TaskError> | undefined;
  startOutcome(spec, (outcome) => {
    settled = outcome;
  });
  await flushPromises();
  return settled;
}

function startOutcome(spec: NativeActivitySpec, onSettled: (outcome: Result<void, TaskError>) => void): void {
  spec.run(createMock()).then(onSettled, () => {});
}

async function setup(): Promise<ReturnType<typeof import('./use-background-tasks').useBackgroundTasks>> {
  const { useBackgroundTasks } = await import('./use-background-tasks');
  return useBackgroundTasks();
}

describe('useBackgroundTasks', () => {
  beforeEach(() => {
    vi.resetModules();
    specs.length = 0;
    submitTask.mockClear();
    forget.mockClear();
    updateReason.mockClear();
  });

  it('should mirror a started task as a background activity that is not interruptible and is forgotten unless it fails', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'started' }));

    expect(specs).toHaveLength(1);
    expect(specs[0]).toMatchObject({
      forgetUnlessFailed: true,
      id: 'background-task:evm_transactions:7:eth:0xabc',
      interruptible: false,
      kind: ActivityKind.BACKGROUND_TASK,
      lane: BACKGROUND_LANE,
      subtitle: { key: 'task_center.activity.background_task.evm_transactions', params: { address: '0xabc' } },
      title: 'task_center.background_task.evm_transactions',
    });
  });

  it('should keep the mirror running until the task ends, then complete it', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    expect(await outcomeOf(0)).toBeUndefined();

    onStatus(status(transactions, { status: 'finished' }));
    expect(await outcomeOf(0)).toEqual({ ok: true, value: undefined });
  });

  it('should fail the mirror with the error of a failure treated as an error', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    onStatus(status(transactions, { error: 'etherscan is down', status: 'failed' }));

    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
    expect(hasTag(outcome.error, 'TaskFailed')).toBe(true);
    expect(outcome.error.message).toBe('etherscan is down');
  });

  it('should complete the mirror of a failure the backend does not treat as an error', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    onStatus(status(transactions, { status: 'failed' }));

    expect(await outcomeOf(0)).toEqual({ ok: true, value: undefined });
  });

  it('should settle the mirror of a cancelled task as cancelled by the backend', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    onStatus(status(transactions, { status: 'cancelled' }));

    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
    expect(hasTag(outcome.error, 'BackendCancelled')).toBe(true);
  });

  it('should mirror a task once however many times it is announced', async () => {
    const { onStatus, resync } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    onStatus(status(transactions, { status: 'started' }));
    resync([transactions], Date.now() + 1);

    expect(submitTask).toHaveBeenCalledOnce();
  });

  it.each(['gnosis_pay_events', 'monerium_orders'])('should mirror a started %s import while it runs', async (kind) => {
    const { onStatus } = await setup();
    onStatus(status({ id: 11, kind, name: 'Backfill', startedAt: 1, subject: {} }, { status: 'started' }));

    expect(specs).toHaveLength(1);
    expect(specs[0]).toMatchObject({ id: `background-task:${kind}:11`, title: `task_center.background_task.${kind}` });
  });

  it('should give upkeep of kind other no row while it runs, and a failed row named by the backend when it fails', async () => {
    const upkeep: BackgroundTask = { id: 9, kind: 'other', name: 'Update ilk cache', startedAt: 1, subject: {} };
    const { onStatus } = await setup();
    onStatus(status(upkeep, { status: 'started' }));
    onStatus(status(upkeep, { status: 'finished' }));
    expect(submitTask).not.toHaveBeenCalled();

    onStatus(status(upkeep, { error: 'node unreachable', status: 'failed' }));
    expect(specs[0]?.subtitle).toBe('Update ilk cache');
    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
    expect(outcome.error.message).toBe('node unreachable');
  });

  it('should show a failure whose start was never seen, as a held message delivers it', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { error: 'etherscan is down', status: 'failed' }));

    expect(submitTask).toHaveBeenCalledOnce();
    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
  });

  it('should ignore an end with no error for a task it never mirrored', async () => {
    const { onStatus } = await setup();
    onStatus(status(transactions, { status: 'finished' }));

    expect(submitTask).not.toHaveBeenCalled();
  });

  it('should mirror a running task the periodic data lists and the messages missed', async () => {
    const { resync } = await setup();
    resync([transactions], Date.now());

    expect(specs[0]?.id).toBe('background-task:evm_transactions:7:eth:0xabc');
    expect(await outcomeOf(0)).toBeUndefined();
  });

  it('should complete a mirror whose task the periodic data no longer lists', async () => {
    vi.useFakeTimers({ now: 1_000 });
    const { onStatus, resync } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    resync([], 2_000);
    vi.useRealTimers();

    expect(await outcomeOf(0)).toEqual({ ok: true, value: undefined });
  });

  it('should show a failure that arrives right after the periodic data settled its row', async () => {
    vi.useFakeTimers({ now: 1_000 });
    const { onStatus, resync } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    resync([], 2_000);
    onStatus(status(transactions, { error: 'indexer down', status: 'failed' }));
    vi.useRealTimers();

    expect(specs).toHaveLength(2);
    const outcome = await outcomeOf(1);
    assert(outcome && !outcome.ok);
    expect(outcome.error.message).toBe('indexer down');
  });

  it('should leave a mirror created after the periodic request was sent', async () => {
    vi.useFakeTimers({ now: 3_000 });
    const { onStatus, resync } = await setup();
    onStatus(status(transactions, { status: 'started' }));
    resync([], 2_000);
    vi.useRealTimers();

    expect(await outcomeOf(0)).toBeUndefined();
  });

  it('should surface a persisted cost-basis stall once per since, update its reason in place, and clear it on recovery', async () => {
    const { syncCostBasisStalled } = await setup();

    syncCostBasisStalled({ reason: 'rate_limited', since: 1_700_000_000 });
    syncCostBasisStalled({ reason: 'rate_limited', since: 1_700_000_000 });

    expect(submitTask).toHaveBeenCalledOnce();
    expect(updateReason).not.toHaveBeenCalled();
    expect(specs[0]).toMatchObject({
      forgetUnlessFailed: true,
      id: 'background-task:cost_basis_stalled:1700000000',
      kind: ActivityKind.BACKGROUND_TASK,
      subtitle: { key: 'task_center.activity.background_task.historical_balances' },
      title: 'task_center.background_task.historical_balances',
    });
    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
    expect(hasTag(outcome.error, 'Skipped')).toBe(true);
    expect(outcome.error).toMatchObject({
      attention: true,
      message: 'task_center.cost_basis_stalled.resumes_automatically::task_center.cost_basis_stalled.rate_limited',
    });

    // Flipping the reason during the same stall updates the row in place without resubmitting.
    syncCostBasisStalled({ reason: 'network', since: 1_700_000_000 });
    expect(submitTask).toHaveBeenCalledOnce();
    expect(updateReason).toHaveBeenCalledWith(
      'background-task:cost_basis_stalled:1700000000',
      'task_center.cost_basis_stalled.resumes_automatically::task_center.cost_basis_stalled.network',
    );

    // A later stall (new since) submits the new row without calling forget (dock supersession forgets the old one).
    syncCostBasisStalled({ reason: 'network', since: 1_700_003_600 });
    expect(forget).not.toHaveBeenCalled();
    expect(submitTask).toHaveBeenCalledTimes(2);
    const second = await outcomeOf(1);
    assert(second && !second.ok);
    expect(hasTag(second.error, 'Skipped')).toBe(true);
    expect(second.error).toMatchObject({
      attention: true,
      message: 'task_center.cost_basis_stalled.resumes_automatically::task_center.cost_basis_stalled.network',
    });

    // Clearing removes the stalled row from the dock.
    syncCostBasisStalled(undefined);
    expect(forget).toHaveBeenCalledWith('background-task:cost_basis_stalled:1700003600');
  });

  it('should update a cost-basis stall reason after submitTask settles when the reason flips on the same tick', async () => {
    let resolveSubmit!: (outcome: TaskOutcome) => void;
    submitTask.mockImplementationOnce(async (spec: NativeActivitySpec): Promise<TaskOutcome> => {
      specs.push(spec);
      return new Promise<TaskOutcome>((resolve) => {
        resolveSubmit = resolve;
      });
    });

    const { syncCostBasisStalled } = await setup();
    syncCostBasisStalled({ reason: 'rate_limited', since: 1_700_000_000 });
    syncCostBasisStalled({ reason: 'network', since: 1_700_000_000 });
    updateReason.mockClear();

    resolveSubmit(createMock<TaskOutcome>());
    await flushPromises();

    expect(submitTask).toHaveBeenCalledOnce();
    expect(forget).not.toHaveBeenCalled();
    expect(updateReason).toHaveBeenCalledWith(
      'background-task:cost_basis_stalled:1700000000',
      'task_center.cost_basis_stalled.resumes_automatically::task_center.cost_basis_stalled.network',
    );
  });

  it('should forget a cost-basis stall after submitTask settles when cleared on the same tick', async () => {
    let resolveSubmit!: (outcome: TaskOutcome) => void;
    submitTask.mockImplementationOnce(async (spec: NativeActivitySpec): Promise<TaskOutcome> => {
      specs.push(spec);
      return new Promise<TaskOutcome>((resolve) => {
        resolveSubmit = resolve;
      });
    });

    const { syncCostBasisStalled } = await setup();
    syncCostBasisStalled({ reason: 'rate_limited', since: 1_700_000_000 });
    syncCostBasisStalled(undefined);
    forget.mockClear();

    resolveSubmit(createMock<TaskOutcome>());
    await flushPromises();

    expect(forget).toHaveBeenCalledWith('background-task:cost_basis_stalled:1700000000');
  });

  it('should fall back to the unknown message for an unrecognized stall reason', async () => {
    const { syncCostBasisStalled } = await setup();

    syncCostBasisStalled({ reason: 'something_new', since: 1_700_000_123 });

    const outcome = await outcomeOf(0);
    assert(outcome && !outcome.ok);
    expect(hasTag(outcome.error, 'Skipped')).toBe(true);
    expect(outcome.error).toMatchObject({
      attention: true,
      message: 'task_center.cost_basis_stalled.resumes_automatically::task_center.cost_basis_stalled.unknown',
    });
  });

  describe('cost-basis stall resume timing', () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    it('should format short waits with clock time only, longer waits with duration and time, and update in place', async () => {
      vi.useFakeTimers();
      const nowSec = 1_700_000_000;
      vi.setSystemTime(nowSec * 1000);
      const { syncCostBasisStalled } = await setup();

      // Short wait (< 60s): clock time only so it never goes stale between polls.
      const retryInSeconds = nowSec + 45;
      syncCostBasisStalled({ reason: 'rate_limited', retryAt: retryInSeconds, since: nowSec });
      const outcome = await outcomeOf(0);
      assert(outcome && !outcome.ok);
      expect(outcome.error).toMatchObject({
        attention: true,
        message: [
          'task_center.cost_basis_stalled.resumes_at',
          [
            'task_center.cost_basis_stalled.rate_limited',
            dayjs(retryInSeconds * 1000).format('HH:mm:ss'),
          ].join(', '),
        ].join('::'),
      });

      // Advancing past retryAt updates the existing row to "resuming shortly" without resubmitting.
      vi.setSystemTime((retryInSeconds + 1) * 1000);
      syncCostBasisStalled({ reason: 'rate_limited', retryAt: retryInSeconds, since: nowSec });
      expect(submitTask).toHaveBeenCalledOnce();
      expect(updateReason).toHaveBeenCalledWith(
        `background-task:cost_basis_stalled:${nowSec}`,
        'task_center.cost_basis_stalled.resuming_shortly::task_center.cost_basis_stalled.rate_limited',
      );

      // Minute-scale wait formats in minutes and HH:mm.
      const retryInMinutes = retryInSeconds + 1 + 15 * 60;
      syncCostBasisStalled({ reason: 'network', retryAt: retryInMinutes, since: nowSec });
      expect(updateReason).toHaveBeenLastCalledWith(
        `background-task:cost_basis_stalled:${nowSec}`,
        [
          'task_center.cost_basis_stalled.resumes_in',
          [
            'task_center.cost_basis_stalled.duration_minutes::15',
            'task_center.cost_basis_stalled.network',
            dayjs(retryInMinutes * 1000).format('HH:mm'),
          ].join(', '),
        ].join('::'),
      );

      // Exact hour wait formats in hours and HH:mm.
      const retryInHour = retryInSeconds + 1 + 3600;
      syncCostBasisStalled({ reason: 'network', retryAt: retryInHour, since: nowSec });
      expect(updateReason).toHaveBeenLastCalledWith(
        `background-task:cost_basis_stalled:${nowSec}`,
        [
          'task_center.cost_basis_stalled.resumes_in',
          [
            'task_center.cost_basis_stalled.duration_hours::1',
            'task_center.cost_basis_stalled.network',
            dayjs(retryInHour * 1000).format('HH:mm'),
          ].join(', '),
        ].join('::'),
      );

      // Hour + minutes wait formats in hours and minutes.
      const retryInHourAndMinutes = retryInSeconds + 1 + 3600 + 5 * 60;
      syncCostBasisStalled({ reason: 'network', retryAt: retryInHourAndMinutes, since: nowSec });
      expect(updateReason).toHaveBeenLastCalledWith(
        `background-task:cost_basis_stalled:${nowSec}`,
        [
          'task_center.cost_basis_stalled.resumes_in',
          [
            'task_center.cost_basis_stalled.duration_hours_minutes::1, 5',
            'task_center.cost_basis_stalled.network',
            dayjs(retryInHourAndMinutes * 1000).format('HH:mm'),
          ].join(', '),
        ].join('::'),
      );
    });
  });
});
