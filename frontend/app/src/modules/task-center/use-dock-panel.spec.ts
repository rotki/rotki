import { get, set } from '@vueuse/shared';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef, effectScope, nextTick, type Ref, ref } from 'vue';
import { FailureCause } from '@/modules/core/api/failure-cause';
import { type ActivityModel, assembleActivityModel } from '@/modules/task-center/core/model';
import {
  type Activity,
  type ActivityId,
  ActivityKind,
  ActivityPhase,
  ActivitySourceType,
  ActivityStatus,
  makeActivityId,
} from '@/modules/task-center/core/types';
import { DockState } from './dock-state';
import { FINISHED_SECTION_KEY, useDockPanel } from './use-dock-panel';
import { usePendingJobs } from './use-pending-jobs';
import { useTaskDock } from './use-task-dock';

const activities = ref<Activity[]>([]);
const rerun = vi.fn<(activity: Activity) => void>();

vi.mock('@/modules/task-center/use-task-center', () => ({
  useTaskCenter: (): { isActive: ComputedRef<boolean>; model: ComputedRef<ActivityModel> } => {
    const model = computed<ActivityModel>(() => assembleActivityModel(get(activities), (key: string): string => key));
    return { isActive: computed<boolean>(() => get(model).overall.phase === ActivityPhase.WORKING), model };
  },
}));

vi.mock('@/modules/task-center/use-task-controller', () => ({
  useTaskController: (): { rerun: typeof rerun } => ({ rerun }),
}));

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (): Ref<boolean> => ref<boolean>(false),
}));

function activity(kind: ActivityKind, name: string, status: ActivityStatus, parent?: ActivityId, partial: Partial<Activity> = {}): Activity {
  return {
    cancellable: true,
    id: makeActivityId(kind, name),
    kind,
    parent,
    percentage: -1,
    rerunnable: false,
    source: { type: ActivitySourceType.NATIVE },
    status,
    subtitle: name,
    title: `${kind} title`,
    ...partial,
  };
}

const balancesId = makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'run');

/** A balance refresh over three chains, with the given statuses, one of which can be run again. */
function balances(run: ActivityStatus, eth: ActivityStatus, gnosis: ActivityStatus, sonic: ActivityStatus): Activity[] {
  return [
    activity(ActivityKind.BLOCKCHAIN_BALANCES, 'run', run),
    activity(ActivityKind.BLOCKCHAIN_BALANCES, 'eth', eth, balancesId),
    activity(ActivityKind.BLOCKCHAIN_BALANCES, 'gnosis', gnosis, balancesId, { rerunnable: true }),
    activity(ActivityKind.BLOCKCHAIN_BALANCES, 'sonic', sonic, balancesId),
  ];
}

function csvImport(status: ActivityStatus): Activity {
  return activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
}

let scope: ReturnType<typeof effectScope> | undefined;

function panel(): ReturnType<typeof useDockPanel> {
  scope = effectScope();
  return scope.run(() => {
    const { children, jobs } = usePendingJobs();
    return useDockPanel(jobs, children);
  })!;
}

async function transition(next: Activity[]): Promise<void> {
  set(activities, next);
  await nextTick();
}

const { COMPLETE, FAILED, RUNNING, SKIPPED } = ActivityStatus;

describe('useDockPanel', () => {
  beforeEach(() => {
    set(activities, []);
    rerun.mockClear();
  });

  afterEach(() => {
    scope?.stop();
    scope = undefined;
  });

  describe('while working', () => {
    it('should list the jobs in flight, and count their leaves', () => {
      set(activities, [...balances(RUNNING, COMPLETE, RUNNING, FAILED), csvImport(RUNNING)]);
      const { roots, summary, tally, title, total } = panel();

      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.CSV_IMPORT]);
      expect(get(total)).toBe(4);
      expect(get(tally)[COMPLETE]).toBe(1);
      expect(get(tally)[RUNNING]).toBe(2);
      expect(get(title)).toBe('task_dock.panel.title.working');
      expect(get(summary)).toBe(true);
    });

    it('should not summarise a single job, whose own row shows its progress', () => {
      set(activities, balances(RUNNING, COMPLETE, RUNNING, RUNNING));

      expect(get(panel().summary)).toBe(false);
    });

    it('should list jobs in the order they started, not by kind, and not move one that fails', () => {
      const history = makeActivityId(ActivityKind.HISTORY_SYNC, 'refresh');
      const long = Date.now() - 60_000;
      set(activities, [
        activity(ActivityKind.HISTORY_SYNC, 'refresh', RUNNING, undefined, { startedAt: long + 1000 }),
        activity(ActivityKind.TX_SYNC, 'eth', FAILED, history),
        activity(ActivityKind.TX_SYNC, 'gnosis', RUNNING, history),
        csvImport(RUNNING),
        ...balances(RUNNING, COMPLETE, RUNNING, RUNNING).map(item => ({ ...item, startedAt: long })),
      ].map(item => (item.kind === ActivityKind.CSV_IMPORT ? { ...item, startedAt: long + 2000 } : item)));

      expect(get(panel().roots).map(root => root.kind)).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.HISTORY_SYNC, ActivityKind.CSV_IMPORT]);
    });

    it('should keep a job that finishes mid-run where it was until the run ends', async () => {
      const long = Date.now() - 60_000;
      const longImport = (status: ActivityStatus): Activity => ({ ...csvImport(status), startedAt: long });
      const later = balances(RUNNING, RUNNING, RUNNING, RUNNING).map(item => ({ ...item, startedAt: long + 1000 }));
      set(activities, [longImport(RUNNING), ...later]);
      const { roots } = panel();
      await nextTick();

      await transition([longImport(COMPLETE), ...later]);

      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT, ActivityKind.BLOCKCHAIN_BALANCES]);
    });

    it('should not list a job until it has run for a moment, unless it fails', async () => {
      const long = Date.now() - 60_000;
      const history = makeActivityId(ActivityKind.HISTORY_SYNC, 'refresh');
      set(activities, [
        ...balances(RUNNING, RUNNING, RUNNING, RUNNING).map(item => ({ ...item, startedAt: long })),
        activity(ActivityKind.PRICES, 'latest', RUNNING, undefined, { startedAt: Date.now() }),
        activity(ActivityKind.HISTORY_SYNC, 'refresh', RUNNING, undefined, { startedAt: Date.now() }),
        activity(ActivityKind.TX_SYNC, 'eth', FAILED, history),
        activity(ActivityKind.TX_SYNC, 'gnosis', RUNNING, history),
      ]);

      expect(get(panel().roots).map(root => root.kind)).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.HISTORY_SYNC]);
    });

    it('should split running jobs into the ones a bulk stop may interrupt and the ones it leaves running', () => {
      set(activities, [
        ...balances(RUNNING, RUNNING, RUNNING, RUNNING),
        activity(ActivityKind.CSV_IMPORT, 'import', RUNNING),
        activity(ActivityKind.HISTORY_SYNC, 'refresh', RUNNING),
      ]);
      const { stoppable, unstoppable } = panel();

      expect(get(stoppable).map(root => root.kind).sort()).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.HISTORY_SYNC]);
      expect(get(unstoppable).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
    });

    it('should leave running a job of a safe kind whose subtree deletes before re-deriving', () => {
      const refreshId = makeActivityId(ActivityKind.HISTORY_SYNC, 'refresh');
      set(activities, [
        activity(ActivityKind.HISTORY_SYNC, 'refresh', RUNNING),
        activity(ActivityKind.TX_DECODING, 'redecode', RUNNING, refreshId, { resets: true }),
      ]);
      const { stoppable, unstoppable } = panel();

      expect(get(stoppable)).toEqual([]);
      expect(get(unstoppable).map(root => root.id)).toEqual([refreshId]);
    });

    it('should offer nothing to retry while work still runs, even with a leaf already failed', () => {
      set(activities, balances(RUNNING, COMPLETE, FAILED, RUNNING));

      expect(get(panel().retryable)).toEqual([]);
    });
  });

  describe('once the run settles', () => {
    it('should say the run finished with problems, counting failed leaves across every job', async () => {
      set(activities, [csvImport(RUNNING), ...balances(RUNNING, RUNNING, RUNNING, RUNNING)]);
      const { tally, title } = panel();

      await transition([csvImport(FAILED), ...balances(COMPLETE, COMPLETE, FAILED, COMPLETE)]);

      expect(get(title)).toBe('task_dock.panel.title.problems');
      expect(get(tally)[FAILED]).toBe(2);
    });

    it('should offer to retry only the failed leaves that can run again, and rerun each of them', async () => {
      set(activities, balances(RUNNING, RUNNING, RUNNING, RUNNING));
      const { retryable, retryFailed } = panel();

      await transition(balances(COMPLETE, COMPLETE, FAILED, FAILED));

      expect(get(retryable).map(leaf => leaf.id)).toEqual([makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'gnosis')]);

      retryFailed();

      expect(rerun).toHaveBeenCalledOnce();
      expect(rerun.mock.calls[0]?.[0]).toMatchObject({ id: makeActivityId(ActivityKind.BLOCKCHAIN_BALANCES, 'gnosis') });
    });

    it('should leave out of retry a failed leaf no retry can fix', async () => {
      const withCause = (run: ActivityStatus, gnosis: ActivityStatus): Activity[] => [
        activity(ActivityKind.BLOCKCHAIN_BALANCES, 'run', run),
        activity(ActivityKind.BLOCKCHAIN_BALANCES, 'gnosis', gnosis, balancesId, { failureCause: FailureCause.AUTH, rerunnable: true }),
      ];
      set(activities, withCause(RUNNING, RUNNING));
      const { retryable } = panel();

      await transition(withCause(COMPLETE, FAILED));

      expect(get(retryable)).toEqual([]);
    });

    it('should say a clean run finished, with nothing to retry', async () => {
      set(activities, balances(RUNNING, RUNNING, RUNNING, RUNNING));
      const { retryable, title } = panel();

      await transition(balances(COMPLETE, COMPLETE, COMPLETE, COMPLETE));

      expect(get(title)).toBe('task_dock.panel.title.finished');
      expect(get(retryable)).toEqual([]);
    });

    it('should list a job the user started above the upkeep that started before it', async () => {
      const imported = (status: ActivityStatus): Activity =>
        activity(ActivityKind.ACCOUNTS, 'import', status, undefined, { startedAt: 2, userStarted: true });
      const background = (status: ActivityStatus): Activity[] =>
        balances(status, status, status, status).map(item => (item.parent ? item : { ...item, startedAt: 1 }));
      set(activities, [...background(RUNNING), imported(RUNNING)]);
      const { roots } = panel();

      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.ACCOUNTS]);

      await transition([...background(COMPLETE), imported(COMPLETE)]);

      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.ACCOUNTS, ActivityKind.BLOCKCHAIN_BALANCES]);
    });

    it('should say the run needs attention, listing only the job whose skip asked for it', async () => {
      set(activities, [csvImport(RUNNING), ...balances(RUNNING, RUNNING, RUNNING, RUNNING)]);
      const { roots, title } = panel();

      const skipped = balances(COMPLETE, COMPLETE, SKIPPED, COMPLETE)
        .map(item => (item.status === SKIPPED ? { ...item, attention: true } : item));
      await transition([csvImport(COMPLETE), ...skipped]);

      expect(get(title)).toBe('task_dock.panel.title.attention');
      expect(get(roots).map(root => root.id)).toEqual([balancesId]);
    });
  });

  describe('bulk dismiss', () => {
    /** Timed from now, so settling at once leaves it too brief for the panel to list. */
    const briefPrices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status, undefined, { startedAt: Date.now() });

    it('should offer a bulk dismiss for a clean run reported with more than one row', async () => {
      set(activities, [csvImport(RUNNING), ...balances(RUNNING, RUNNING, RUNNING, RUNNING)]);
      const { canDismissAll } = panel();
      expect(get(canDismissAll)).toBe(false);

      await transition([csvImport(COMPLETE), ...balances(COMPLETE, COMPLETE, COMPLETE, COMPLETE)]);

      expect(get(canDismissAll)).toBe(true);
    });

    it('should not offer a bulk dismiss for a clean run with a single row', async () => {
      set(activities, [csvImport(RUNNING)]);
      const { canDismissAll } = panel();

      await transition([csvImport(COMPLETE)]);

      expect(get(canDismissAll)).toBe(false);
    });

    it('should not offer a bulk dismiss while failures are reported, since only the failures are listed', async () => {
      const prices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status);
      set(activities, [csvImport(RUNNING), prices(RUNNING), ...balances(RUNNING, RUNNING, RUNNING, RUNNING)]);
      const { canDismissAll, roots } = panel();

      await transition([csvImport(FAILED), prices(COMPLETE), ...balances(COMPLETE, COMPLETE, FAILED, COMPLETE)]);

      expect(get(roots).map(root => root.kind).sort()).toEqual([ActivityKind.BLOCKCHAIN_BALANCES, ActivityKind.CSV_IMPORT].sort());
      expect(get(canDismissAll)).toBe(false);
    });

    it('should count rows rather than jobs, leaving out work too brief to list', async () => {
      set(activities, [csvImport(RUNNING), briefPrices(RUNNING)]);
      const { canDismissAll, roots } = panel();

      await transition([csvImport(COMPLETE), briefPrices(COMPLETE)]);

      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
      expect(get(canDismissAll)).toBe(false);
    });

    it('should keep listing only the rows that were shown once they are dismissed', async () => {
      set(activities, [csvImport(RUNNING), briefPrices(RUNNING)]);
      const { roots } = panel();
      await transition([csvImport(COMPLETE), briefPrices(COMPLETE)]);

      useTaskDock().acknowledgeFinished();
      await nextTick();

      expect(get(useTaskDock().state)).toBe(DockState.DISMISSED);
      expect(get(roots).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
    });
  });

  describe('sections', () => {
    it('should give no heading to a kind listed once, since its job already names it', () => {
      set(activities, [...balances(RUNNING, RUNNING, RUNNING, RUNNING), csvImport(RUNNING)]);

      expect(get(panel().sections).map(section => section.title)).toEqual([undefined, undefined]);
    });

    it('should keep every job its own untitled section while work runs, so none moves to join its kind', () => {
      set(activities, [
        activity(ActivityKind.EXCHANGE_BALANCES, 'kraken', RUNNING),
        csvImport(RUNNING),
        activity(ActivityKind.EXCHANGE_BALANCES, 'binance', RUNNING),
      ]);

      const sections = get(panel().sections);

      expect(sections.map(section => section.roots.length)).toEqual([1, 1, 1]);
      expect(sections.map(section => section.title)).toEqual([undefined, undefined, undefined]);
    });

    it('should head a kind reported more than once, grouping its jobs together, once the run settles', async () => {
      const jobs = (status: ActivityStatus): Activity[] => [
        activity(ActivityKind.EXCHANGE_BALANCES, 'kraken', status),
        activity(ActivityKind.PRICES, 'prices', status),
        activity(ActivityKind.EXCHANGE_BALANCES, 'binance', status),
      ];
      set(activities, jobs(RUNNING));
      const { sections } = panel();
      await nextTick();

      await transition(jobs(COMPLETE));

      expect(get(sections).map(section => section.roots.length)).toEqual([2, 1]);
      expect(get(sections)[0]?.title).toBeDefined();
      expect(get(sections)[1]?.title).toBeUndefined();
    });
  });

  describe('section folding', () => {
    const long = Date.now() - 60_000;

    /** Exchange jobs named by `statuses`' keys, started a second apart in that order, so they list in it. */
    function exchanges(statuses: Record<string, ActivityStatus>): Activity[] {
      return Object.entries(statuses).map(([name, status], index) =>
        activity(ActivityKind.EXCHANGE_BALANCES, name, status, undefined, { startedAt: long + index * 1000 }));
    }

    /** Lists every job while running first, since the panel only reports jobs it has shown. */
    async function settle(statuses: Record<string, ActivityStatus>): Promise<ReturnType<typeof useDockPanel>> {
      set(activities, exchanges(Object.fromEntries(Object.keys(statuses).map(name => [name, RUNNING]))));
      const dock = panel();
      await nextTick();
      await transition(exchanges(statuses));
      return dock;
    }

    it('should fold the finished jobs leading the list into one row while work runs', async () => {
      const { sections } = await settle({ binance: COMPLETE, kraken: COMPLETE, okx: RUNNING });

      expect(get(sections).map(section => section.key)).toEqual([FINISHED_SECTION_KEY, makeActivityId(ActivityKind.EXCHANGE_BALANCES, 'okx')]);
      expect(get(sections)[0]).toMatchObject({ folded: true, title: expect.stringContaining('task_dock.panel.finished_group') });
      expect(get(sections)[0]?.roots).toHaveLength(2);
    });

    it('should leave a single finished job, or one between running jobs, where it is', async () => {
      const single = await settle({ binance: COMPLETE, kraken: RUNNING });
      expect(get(single.sections).some(section => section.folded)).toBe(false);
      scope?.stop();

      const between = await settle({ binance: RUNNING, kraken: COMPLETE, okx: COMPLETE, gemini: RUNNING });
      expect(get(between.sections).some(section => section.folded)).toBe(false);
    });

    it('should stop the fold at a job that failed, so its failure stays in view', async () => {
      const { sections } = await settle({ binance: COMPLETE, kraken: COMPLETE, okx: FAILED, gemini: RUNNING });

      expect(get(sections).map(section => section.roots.length)).toEqual([2, 1, 1]);
      expect(get(sections)[1]?.folded).toBeFalsy();
    });

    it('should fold a settled kind to its heading once it has enough jobs to crowd the panel', async () => {
      const three = await settle({ a: COMPLETE, b: COMPLETE, c: COMPLETE });
      expect(get(three.sections)[0]).toMatchObject({ folded: false, kindHeading: true });
      scope?.stop();

      const four = await settle({ a: COMPLETE, b: COMPLETE, c: COMPLETE, d: COMPLETE });
      expect(get(four.sections)[0]).toMatchObject({ folded: true, kindHeading: true });
    });
  });

  it('should count the skips that asked for attention apart from the routine ones', () => {
    set(activities, balances(RUNNING, COMPLETE, SKIPPED, SKIPPED).map(item => (item.subtitle === 'gnosis' ? { ...item, attention: true } : item)));

    expect(get(panel().attention)).toBe(1);
  });
});
