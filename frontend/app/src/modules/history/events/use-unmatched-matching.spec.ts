import { get, set } from '@vueuse/shared';
import flushPromises from 'flush-promises';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, ref } from 'vue';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import { assetMovementMatchActivity } from './history-events.activity';
import { useAutoMatchingTask } from './use-unmatched-matching';

const { spies } = vi.hoisted(() => ({
  spies: {
    signalEventsModified: vi.fn(),
    submitTask: vi.fn(),
  },
}));

const mockIsActive = ref<boolean>(false);

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): object => ({
    statusOf: (): { active: boolean } => ({ active: get(mockIsActive) }),
    submitTask: spies.submitTask,
  }),
}));

vi.mock('@/modules/task-center/use-task-center', () => ({
  useTaskCenter: (): object => ({
    useIsActive: () => computed<boolean>(() => get(mockIsActive)),
  }),
}));

vi.mock('@/modules/history/use-history-store', () => ({
  useHistoryStore: (): object => ({
    signalEventsModified: spies.signalEventsModified,
  }),
}));

vi.mock('@/modules/premium/use-fetch-premium-capabilities', () => ({
  useFetchPremiumCapabilities: (): object => ({ fetchCapabilities: vi.fn() }),
}));

describe('useAutoMatchingTask', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    set(mockIsActive, false);
  });

  it('should wait for an in-flight run started by triggerAutoMatching without submitting a duplicate', async () => {
    let finishTask!: (outcome: ReturnType<typeof ok<void>>) => void;
    spies.submitTask.mockImplementationOnce(async () => new Promise((resolve) => {
      finishTask = resolve;
    }));
    const onMatched = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const loading = ref<boolean>(false);
    const { triggerAutoMatching } = useAutoMatchingTask({
      activity: assetMovementMatchActivity,
      allowed: true,
      failureLog: 'Failed:',
      loading,
      minimumTier: null,
      onMatched,
      trigger: vi.fn().mockResolvedValue({ taskId: 1 }),
    });

    const first = triggerAutoMatching();
    await flushPromises();

    let secondResolved = false;
    const second = triggerAutoMatching().then(() => {
      secondResolved = true;
    });
    await flushPromises();

    expect(spies.submitTask).toHaveBeenCalledOnce();
    expect(secondResolved).toBe(false);

    finishTask(ok(undefined));
    await Promise.all([first, second]);

    expect(secondResolved).toBe(true);
    expect(onMatched).toHaveBeenCalledOnce();
    expect(spies.signalEventsModified).toHaveBeenCalledOnce();
    expect(get(loading)).toBe(false);
  });

  it('should wait for an externally active matching task to finish without starting a duplicate', async () => {
    set(mockIsActive, true);
    const onMatched = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const loading = ref<boolean>(false);
    const { triggerAutoMatching } = useAutoMatchingTask({
      activity: assetMovementMatchActivity,
      allowed: true,
      failureLog: 'Failed:',
      loading,
      minimumTier: null,
      onMatched,
      trigger: vi.fn().mockResolvedValue({ taskId: 1 }),
    });

    let resolved = false;
    const run = triggerAutoMatching().then(() => {
      resolved = true;
    });
    await flushPromises();

    expect(spies.submitTask).not.toHaveBeenCalled();
    expect(resolved).toBe(false);

    set(mockIsActive, false);
    await run;

    expect(resolved).toBe(true);
    expect(spies.submitTask).not.toHaveBeenCalled();
    expect(onMatched).not.toHaveBeenCalled();
  });

  it('should clear loading if submitTask or onMatched throws unexpectedly', async () => {
    spies.submitTask.mockResolvedValueOnce(ok(undefined));
    const onMatched = vi.fn<() => Promise<void>>().mockRejectedValueOnce(new Error('refresh failed'));
    const loading = ref<boolean>(false);
    const { triggerAutoMatching } = useAutoMatchingTask({
      activity: assetMovementMatchActivity,
      allowed: true,
      failureLog: 'Failed:',
      loading,
      minimumTier: null,
      onMatched,
      trigger: vi.fn().mockResolvedValue({ taskId: 1 }),
    });

    await expect(triggerAutoMatching()).rejects.toThrow('refresh failed');
    expect(get(loading)).toBe(false);
  });

  it('should do nothing when matching is not allowed', async () => {
    const onMatched = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const loading = ref<boolean>(false);
    const { triggerAutoMatching } = useAutoMatchingTask({
      activity: assetMovementMatchActivity,
      allowed: false,
      failureLog: 'Failed:',
      loading,
      minimumTier: null,
      onMatched,
      trigger: vi.fn().mockResolvedValue({ taskId: 1 }),
    });

    await triggerAutoMatching();

    expect(spies.submitTask).not.toHaveBeenCalled();
    expect(onMatched).not.toHaveBeenCalled();
    expect(get(loading)).toBe(false);
  });

  it('should not refresh or signal modified events when the task fails', async () => {
    spies.submitTask.mockResolvedValueOnce(err(TaskFailed({ message: 'boom' })));
    const onMatched = vi.fn<() => Promise<void>>().mockResolvedValue(undefined);
    const loading = ref<boolean>(false);
    const { triggerAutoMatching } = useAutoMatchingTask({
      activity: assetMovementMatchActivity,
      allowed: true,
      failureLog: 'Failed:',
      loading,
      minimumTier: null,
      onMatched,
      trigger: vi.fn().mockResolvedValue({ taskId: 1 }),
    });

    await triggerAutoMatching();

    expect(onMatched).not.toHaveBeenCalled();
    expect(spies.signalEventsModified).not.toHaveBeenCalled();
    expect(get(loading)).toBe(false);
  });
});
