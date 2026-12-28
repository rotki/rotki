import type { ResultAsync } from 'plainfp/result-async';
import { neverSettles } from '@test/utils/never-settles';
import { err, isErr, isOk, ok, type Result } from 'plainfp/result';
import { hasTag } from 'plainfp/tagged';
import { assert, describe, expect, it, vi } from 'vitest';
import { beginSession, endSession } from '@/modules/core/session/session-lifecycle';
import { Cancelled, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { ActivityKind, makeActivityId } from './core/types';
import { useNativeTask } from './use-native-task';
import { useTaskOrchestrator } from './use-task-orchestrator';

const handler = vi.hoisted(() => ({
  runTask: vi.fn<(task: () => Promise<{ taskId: number }>, label: string, options?: object) => Promise<unknown>>(),
}));

vi.mock('@/modules/core/tasks/use-task-handler', () => ({
  useTaskHandler: (): Record<string, unknown> => ({
    cancelTaskById: vi.fn(async () => true),
    runTask: handler.runTask,
  }),
}));

describe('useNativeTask', () => {
  it('should hand a backend task\'s options to the task handler with the activity\'s label', async () => {
    handler.runTask.mockResolvedValue(ok(12));
    const { submitTask } = useNativeTask();

    await submitTask<number>({
      id: makeActivityId(ActivityKind.CSV_IMPORT, 'options'),
      kind: ActivityKind.CSV_IMPORT,
      run: async ({ runTask }) => runTask<number>(async () => ({ taskId: 3 }), { conflictIsResult: true }),
      title: 'csv-import',
    });

    expect(handler.runTask).toHaveBeenCalledWith(expect.any(Function), 'csv-import', { conflictIsResult: true });
  });

  it('should run the spec and resolve ok on success', async () => {
    const { submitTask } = useNativeTask();
    const run = vi.fn(async () => ok(undefined));

    const outcome = await submitTask({
      id: makeActivityId(ActivityKind.PRICES, 'success'),
      kind: ActivityKind.PRICES,
      run,
      title: 'prices',
    });

    expect(run).toHaveBeenCalledOnce();
    expect(isOk(outcome)).toBe(true);
  });

  it('should resolve with the failure outcome when the spec fails', async () => {
    const { submitTask } = useNativeTask();

    const outcome = await submitTask({
      id: makeActivityId(ActivityKind.PRICES, 'failure'),
      kind: ActivityKind.PRICES,
      run: async () => err(TaskFailed({ message: 'boom' })),
      title: 'prices',
    });

    assert(isErr(outcome));
    expect(hasTag(outcome.error, 'TaskFailed')).toBe(true);
  });

  it('should keep what a throwing spec threw as the failure\'s cause', async () => {
    const { submitTask } = useNativeTask();
    const thrown = new Error('no response');

    const outcome = await submitTask({
      id: makeActivityId(ActivityKind.PRICES, 'throws'),
      kind: ActivityKind.PRICES,
      run: async () => Promise.reject(thrown),
      title: 'prices',
    });

    assert(isErr(outcome));
    expect(outcome.error).toStrictEqual(TaskFailed({ cause: thrown, message: 'no response' }));
  });

  it('should share the in-flight promise for concurrent same-id submits', async () => {
    const { submitTask } = useNativeTask();
    let release: () => void = () => {};
    const gate = new Promise<void>((resolve) => {
      release = resolve;
    });
    const run = vi.fn(async () => {
      await gate;
      return ok(undefined);
    });
    const spec = {
      id: makeActivityId(ActivityKind.PRICES, 'dup'),
      kind: ActivityKind.PRICES,
      run,
      title: 'prices',
    };

    const first = submitTask(spec);
    const second = submitTask(spec);
    expect(first).toBe(second);

    release();
    await Promise.all([first, second]);
    expect(run).toHaveBeenCalledOnce();
  });

  describe('interruptible', () => {
    // Work core must not be stopped half way (replacing the user db) has no cancel handle once running
    it('should refuse to cancel a running activity that is not interruptible', async () => {
      const { cancelActivity, submitTask } = useNativeTask();
      const id = makeActivityId(ActivityKind.PRICES, 'not-interruptible');
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });
      const seen: boolean[] = [];

      const outcome = submitTask({
        id,
        interruptible: false,
        kind: ActivityKind.PRICES,
        run: async ({ cancelled }): ResultAsync<void, TaskError> => {
          await gate;
          seen.push(cancelled());
          return ok(undefined);
        },
        title: 'prices',
      });

      expect(useTaskOrchestrator().snapshot().find(item => item.id === id)?.cancellable).toBe(false);
      cancelActivity(ActivityKind.PRICES, 'not-interruptible');
      release();

      expect(isOk(await outcome)).toBe(true);
      expect(seen).toStrictEqual([false]);
    });

    it('should keep a running activity cancellable by default', async () => {
      const { cancelActivity, submitTask } = useNativeTask();
      const id = makeActivityId(ActivityKind.PRICES, 'interruptible');
      let release!: () => void;
      const gate = new Promise<void>((resolve) => {
        release = resolve;
      });

      const outcome = submitTask({
        id,
        kind: ActivityKind.PRICES,
        run: async (): ResultAsync<void, TaskError> => {
          await gate;
          return ok(undefined);
        },
        title: 'prices',
      });

      expect(useTaskOrchestrator().snapshot().find(item => item.id === id)?.cancellable).toBe(true);
      cancelActivity(ActivityKind.PRICES, 'interruptible');
      release();

      const result = await outcome;
      assert(isErr(result));
      expect(hasTag(result.error, 'Cancelled')).toBe(true);
    });
  });

  describe('ctx.cancelled', () => {
    /**
     * Cancelling settles the *record*; it cannot interrupt a running async body, because
     * nothing in JavaScript can. A body with more than one stage therefore runs to completion after
     * the row already says CANCELLED, observed against a real backend as a cancelled chain going
     * on to issue its balance query, `POST /balances/blockchains/eth` landing after the `DELETE`s
     * that aborted its detections.
     */
    it('should tell a running body that it was cancelled', async () => {
      const { cancelActivity, submitTask } = useNativeTask();
      const id = makeActivityId(ActivityKind.PRICES, 'cancel-signal');

      let release!: () => void;
      const firstStageDone = new Promise<void>((resolve) => {
        release = resolve;
      });
      const secondStage = vi.fn();

      const outcome = submitTask({
        id,
        kind: ActivityKind.PRICES,
        run: async ({ cancelled }): ResultAsync<void, TaskError> => {
          await firstStageDone;
          if (cancelled())
            return err(Cancelled({ message: 'stopped between stages' }));

          secondStage();
          return ok(undefined);
        },
        title: 'prices',
      });

      cancelActivity(ActivityKind.PRICES, 'cancel-signal');
      release();
      await outcome;

      // The stage after the cancel never ran.
      expect(secondStage).not.toHaveBeenCalled();
    });

    it('should read false for a body that was never cancelled', async () => {
      const { submitTask } = useNativeTask();
      const seen: boolean[] = [];

      await submitTask({
        id: makeActivityId(ActivityKind.PRICES, 'cancel-signal-clean'),
        kind: ActivityKind.PRICES,
        run: async ({ cancelled }): ResultAsync<void, TaskError> => {
          seen.push(cancelled());
          return ok(undefined);
        },
        title: 'prices',
      });

      expect(seen).toStrictEqual([false]);
    });

    /** A session ending has to reach bodies mid-stage too, or they work on for a logged-out user. */
    it('should tell a running body that the session ended', async () => {
      const { reset, submitTask } = useNativeTask();
      let release!: () => void;
      const firstStageDone = new Promise<void>((resolve) => {
        release = resolve;
      });
      const secondStage = vi.fn();

      const outcome = submitTask({
        id: makeActivityId(ActivityKind.PRICES, 'cancel-signal-reset'),
        kind: ActivityKind.PRICES,
        run: async ({ cancelled }): ResultAsync<void, TaskError> => {
          await firstStageDone;
          if (cancelled())
            return err(Cancelled({ message: 'session ended' }));

          secondStage();
          return ok(undefined);
        },
        title: 'prices',
      });

      reset();
      release();
      await outcome;

      expect(secondStage).not.toHaveBeenCalled();
    });
  });

  describe('supersedeTask', () => {
    const stalls = async (): ResultAsync<void, TaskError> => new Promise<Result<void, TaskError>>(() => {});

    /**
     * `submitTask` dedups, so a user asking for fresh data while a background run is in flight
     * would be handed that run's promise *and its parameters*. Superseding replaces it instead.
     */
    it('should replace a run already in flight', async () => {
      const { submitTask, supersedeTask } = useNativeTask();
      const id = makeActivityId(ActivityKind.PRICES, 'supersede-replaces');

      const background = submitTask({ id, kind: ActivityKind.PRICES, run: stalls, title: 'prices' });

      const run = vi.fn(async () => ok(undefined));
      await supersedeTask({ id, kind: ActivityKind.PRICES, run, title: 'prices' });

      // The new spec actually ran, rather than dedupping onto the stalled one.
      expect(run).toHaveBeenCalledOnce();
      // And the abandoned caller was settled, not stranded.
      await expect(background).resolves.toBeDefined();
    });

    /**
     * The regression this helper exists to prevent. `finish()` is what frees the id, and it runs
     * when the cancelled activity settles, so submitting without awaiting dedups onto the corpse
     * and the new spec never runs. Dropping the `await` in `supersedeTask` fails this.
     */
    it('should not dedup the replacement onto the cancelled run', async () => {
      const { submitTask, supersedeTask } = useNativeTask();
      const id = makeActivityId(ActivityKind.PRICES, 'supersede-frees-id');

      const background = submitTask({ id, kind: ActivityKind.PRICES, run: stalls, title: 'prices' });
      const run = vi.fn(async () => ok(undefined));

      const outcome = await supersedeTask({ id, kind: ActivityKind.PRICES, run, title: 'prices' });

      expect(isOk(outcome)).toBe(true);
      expect(run).toHaveBeenCalledOnce();
      await background;
    });

    it('should just submit when nothing is in flight', async () => {
      const { supersedeTask } = useNativeTask();
      const run = vi.fn(async () => ok(undefined));

      await supersedeTask({
        id: makeActivityId(ActivityKind.PRICES, 'supersede-idle'),
        kind: ActivityKind.PRICES,
        run,
        title: 'prices',
      });

      expect(run).toHaveBeenCalledOnce();
    });
  });

  describe('reset', () => {
    /** Only the orchestrator can settle this, which is the whole point of the two tests below. */

    it('should settle a caller waiting on work that reset dropped, which would poison the id', async () => {
      const { submitTask } = useNativeTask();
      const orchestrator = useTaskOrchestrator();
      const id = makeActivityId(ActivityKind.PRICES, 'reset-settles');

      const outcome = submitTask({
        id,
        kind: ActivityKind.PRICES,
        run: neverSettles,
        title: 'prices',
      });

      orchestrator.reset();

      const raced = await Promise.race([
        outcome.then(() => 'settled'),
        new Promise<string>((resolve) => {
          setTimeout(resolve, 50, 'HUNG');
        }),
      ]);

      expect(raced).toBe('settled');
    });

    it('should free the activity id on reset, so the same activity runs again instead of dedupping onto the abandoned promise', async () => {
      const { submitTask } = useNativeTask();
      const orchestrator = useTaskOrchestrator();
      const id = makeActivityId(ActivityKind.PRICES, 'reset-reruns');

      const abandoned = submitTask({
        id,
        kind: ActivityKind.PRICES,
        run: neverSettles,
        title: 'prices',
      });

      orchestrator.reset();
      await abandoned;

      const run = vi.fn(async () => ok(undefined));
      await submitTask({ id, kind: ActivityKind.PRICES, run, title: 'prices' });

      expect(run).toHaveBeenCalledOnce();
    });

    it('should start new work after reset even when every lane slot was taken', async () => {
      const { submitTask } = useNativeTask();
      const orchestrator = useTaskOrchestrator();

      const abandoned = [1, 2, 3, 4].map(async n => submitTask({
        id: makeActivityId(ActivityKind.PRICES, `slot-${n}`),
        kind: ActivityKind.PRICES,
        run: neverSettles,
        title: 'prices',
      }));

      orchestrator.reset();
      await Promise.all(abandoned);

      const run = vi.fn(async () => ok(undefined));
      const raced = await Promise.race([
        submitTask({
          id: makeActivityId(ActivityKind.PRICES, 'after-reset'),
          kind: ActivityKind.PRICES,
          run,
          title: 'prices',
        }).then(() => 'settled'),
        new Promise<string>((resolve) => {
          setTimeout(resolve, 50, 'HUNG');
        }),
      ]);

      expect(raced).toBe('settled');
      expect(run).toHaveBeenCalledOnce();
    });
  });

  describe('without a live session', () => {
    it('should settle a submit cancelled without running or recording it', async () => {
      const { submitTask } = useNativeTask();
      const run = vi.fn(async () => ok(undefined));
      const id = makeActivityId(ActivityKind.ALL_BALANCES, 'after-session');
      endSession();

      const outcome = await submitTask({ id, kind: ActivityKind.ALL_BALANCES, run, title: 'balances' });

      expect(run).not.toHaveBeenCalled();
      assert(isErr(outcome));
      expect(hasTag(outcome.error, 'Cancelled')).toBe(true);
      expect(useTaskOrchestrator().snapshot().some(activity => activity.id === id)).toBe(false);
    });

    it('should run a submit again once the next session begins', async () => {
      const { submitTask } = useNativeTask();
      const run = vi.fn(async () => ok(undefined));
      const spec = { id: makeActivityId(ActivityKind.ALL_BALANCES, 'next-session'), kind: ActivityKind.ALL_BALANCES, run, title: 'balances' };
      endSession();
      await submitTask(spec);

      beginSession();
      const outcome = await submitTask(spec);

      expect(run).toHaveBeenCalledOnce();
      expect(isOk(outcome)).toBe(true);
    });
  });
});
