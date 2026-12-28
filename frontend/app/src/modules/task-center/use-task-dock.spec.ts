import { get, set } from '@vueuse/shared';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, type ComputedRef, effectScope, nextTick, type Ref, ref } from 'vue';
import { msg } from '@/message-key';
import { type ActivityModel, assembleActivityModel } from '@/modules/task-center/core/model';
import {
  type Activity,
  type ActivityId,
  ActivityKind,
  ActivityPhase,
  ActivitySourceType,
  ActivityStatus,
  type ActivityText,
  makeActivityId,
} from '@/modules/task-center/core/types';
import { DockState } from './dock-state';
import { useTaskDock } from './use-task-dock';

const activities = ref<Activity[]>([]);
const showSummary = ref<boolean>(false);

vi.mock('@/modules/settings/use-setting', () => ({
  useSetting: (): Ref<boolean> => showSummary,
}));

/** The ids the dock told the orchestrator to forget; forgetting also drops the activity, as the orchestrator does. */
const forgotten: ActivityId[] = [];

vi.mock('@/modules/task-center/use-task-orchestrator', () => ({
  useTaskOrchestrator: (): { forget: (id: ActivityId) => void } => ({
    forget: (id: ActivityId): void => {
      forgotten.push(id);
      set(activities, get(activities).filter(activity => activity.id !== id));
    },
  }),
}));

vi.mock('@/modules/task-center/use-task-center', () => ({
  useTaskCenter: (): { isActive: ComputedRef<boolean>; model: ComputedRef<ActivityModel> } => {
    const model = computed<ActivityModel>(() => assembleActivityModel(get(activities), (key: string): string => key));
    return { isActive: computed<boolean>(() => get(model).overall.phase === ActivityPhase.WORKING), model };
  },
}));

function activity(kind: ActivityKind, name: string, status: ActivityStatus, parent?: ActivityId): Activity {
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
  };
}

const refreshId = makeActivityId(ActivityKind.HISTORY_SYNC, 'refresh');

/** A history refresh with one chain under it, each in the given status. */
function refresh(status: ActivityStatus, chain: ActivityStatus = status): Activity[] {
  return [
    activity(ActivityKind.HISTORY_SYNC, 'refresh', status),
    activity(ActivityKind.TX_SYNC, 'ethereum', chain, refreshId),
  ];
}

/** Marks the refresh's chain as a skip that asked for attention. */
function attentionOnChain(list: Activity[]): Activity[] {
  return list.map(item => (item.parent === refreshId ? { ...item, attention: true } : item));
}

let scope: ReturnType<typeof effectScope> | undefined;

function dock(): ReturnType<typeof useTaskDock> {
  scope = effectScope();
  return scope.run(() => useTaskDock())!;
}

async function transition(next: Activity[]): Promise<void> {
  set(activities, next);
  await nextTick();
}

/** Leaves the work idle long enough for its batch to end; the next run starts a new one. */
async function endBatch(): Promise<void> {
  await vi.advanceTimersByTimeAsync(1000);
}

describe('useTaskDock', () => {
  beforeEach(() => {
    set(activities, []);
    set(showSummary, false);
    forgotten.length = 0;
  });

  afterEach(() => {
    scope?.stop();
    scope = undefined;
  });

  describe('visibility', () => {
    it('should be working and visible while everything is still queued', () => {
      set(activities, [activity(ActivityKind.HISTORY_SYNC, 'refresh', ActivityStatus.PENDING)]);

      const { state, visible } = dock();

      expect(get(state)).toBe(DockState.WORKING);
      expect(get(visible)).toBe(true);
    });

    it('should hide for a clean run that had already settled before the dock saw it running', () => {
      set(activities, refresh(ActivityStatus.COMPLETE));

      expect(get(dock().visible)).toBe(false);
    });

    it('should report a failure beneath a job that settled before the dock mounted, as one started during login', () => {
      set(activities, refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));

      const { failed, state } = dock();

      expect(get(state)).toBe(DockState.FAILED);
      expect(get(failed).map(root => root.id)).toEqual([refreshId]);
    });
  });

  describe('the outcome of a run', () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it('should keep reporting a clean run, however long it is left, until it is dismissed', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, dismissedFailure, finished, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE));
      await vi.advanceTimersByTimeAsync(60000);

      expect(get(state)).toBe(DockState.DONE);
      expect(get(finished).map(root => root.id)).toEqual([refreshId]);

      acknowledge(refreshId);

      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(dismissedFailure)).toBe(false);
    });

    it('should replace a clean run, dismissed or not, once a new run starts', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, dismissed, finished, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE));
      acknowledge(refreshId);
      await endBatch();
      await transition([...refresh(ActivityStatus.COMPLETE), csvImport(ActivityStatus.RUNNING)]);
      await transition([...refresh(ActivityStatus.COMPLETE), csvImport(ActivityStatus.COMPLETE)]);

      expect(get(state)).toBe(DockState.DONE);
      expect(get(finished).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
      expect(get(dismissed)).toEqual([]);
    });

    it('should report a failure anywhere in a job\'s subtree until acknowledged, then keep it as dismissed', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, dismissed, failed, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      await vi.advanceTimersByTimeAsync(60000);

      expect(get(state)).toBe(DockState.FAILED);
      expect(get(failed).map(root => root.id)).toEqual([refreshId]);

      acknowledge(refreshId);

      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(failed)).toEqual([]);
      expect(get(dismissed).map(root => root.id)).toEqual([refreshId]);
    });

    it('should hold a skip that asked for attention apart from a clean run, and pass a routine skip as one', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { failed, finished, flagged, state } = dock();

      await transition(attentionOnChain(refresh(ActivityStatus.COMPLETE, ActivityStatus.SKIPPED)));

      expect(get(state)).toBe(DockState.ATTENTION);
      expect(get(flagged).map(root => root.id)).toEqual([refreshId]);
      expect(get(finished)).toEqual([]);
      expect(get(failed)).toEqual([]);

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.SKIPPED));

      expect(get(state)).toBe(DockState.DONE);
      expect(get(flagged)).toEqual([]);
    });

    it('should keep a skip that asked for attention through the next run, as a failure is kept', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      set(activities, refresh(ActivityStatus.RUNNING));
      const { finished, flagged, state } = dock();

      const held = attentionOnChain(refresh(ActivityStatus.COMPLETE, ActivityStatus.SKIPPED));
      await transition(held);
      await endBatch();
      await transition([...held, csvImport(ActivityStatus.RUNNING)]);
      await transition([...held, csvImport(ActivityStatus.COMPLETE)]);

      expect(get(state)).toBe(DockState.ATTENTION);
      expect(get(flagged).map(root => root.id)).toEqual([refreshId]);
      expect(get(finished).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
    });

    it('should dismiss only the acknowledged job, keeping the panel open over the other failure', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      set(activities, [...refresh(ActivityStatus.RUNNING), csvImport(ActivityStatus.RUNNING)]);
      const { acknowledge, failed, modelExpanded, state } = dock();
      set(modelExpanded, true);

      await transition([...refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED), csvImport(ActivityStatus.FAILED)]);
      acknowledge(refreshId);

      expect(get(state)).toBe(DockState.FAILED);
      expect(get(failed).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
      expect(get(modelExpanded)).toBe(true);

      acknowledge(makeActivityId(ActivityKind.CSV_IMPORT, 'csv-import'));

      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(modelExpanded)).toBe(false);
    });

    it('should dismiss every finished job at once, keeping a failure and a skip that asked for attention', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      const prices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status);
      const assets = (status: ActivityStatus): Activity => activity(ActivityKind.ASSETS, 'update', status);
      const { COMPLETE, FAILED, RUNNING, SKIPPED } = ActivityStatus;
      set(activities, [...refresh(RUNNING), csvImport(RUNNING), prices(RUNNING), assets(RUNNING)]);
      const { acknowledgeFinished, failed, finished, flagged, modelExpanded, state } = dock();
      set(modelExpanded, true);

      await transition([...attentionOnChain(refresh(COMPLETE, SKIPPED)), csvImport(FAILED), prices(COMPLETE), assets(COMPLETE)]);
      expect(get(finished)).toHaveLength(2);
      acknowledgeFinished();

      expect(get(finished)).toEqual([]);
      expect(get(failed).map(root => root.kind)).toEqual([ActivityKind.CSV_IMPORT]);
      expect(get(flagged).map(root => root.id)).toEqual([refreshId]);
      expect(get(state)).toBe(DockState.FAILED);
      expect(get(modelExpanded)).toBe(true);
    });

    it('should close the panel once dismissing the finished jobs leaves nothing to read', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      set(activities, [...refresh(ActivityStatus.RUNNING), csvImport(ActivityStatus.RUNNING)]);
      const { acknowledgeFinished, dismissed, modelExpanded, state } = dock();
      set(modelExpanded, true);

      await transition([...refresh(ActivityStatus.COMPLETE), csvImport(ActivityStatus.COMPLETE)]);
      acknowledgeFinished();

      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(dismissed)).toHaveLength(2);
      expect(get(modelExpanded)).toBe(false);
    });

    it('should report a dismissed failure afresh as done once the job reruns cleanly', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, dismissed, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      acknowledge(refreshId);
      await transition(refresh(ActivityStatus.RUNNING));
      await transition(refresh(ActivityStatus.COMPLETE));

      expect(get(state)).toBe(DockState.DONE);
      expect(get(dismissed)).toEqual([]);
    });

    it('should keep a dismissed failure through another job\'s clean run, and return to it once that is dismissed', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      const importId = makeActivityId(ActivityKind.CSV_IMPORT, 'csv-import');
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, dismissedFailure, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      acknowledge(refreshId);
      await transition([...refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED), csvImport(ActivityStatus.RUNNING)]);
      await transition([...refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED), csvImport(ActivityStatus.COMPLETE)]);

      expect(get(state)).toBe(DockState.DONE);

      acknowledge(importId);

      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(dismissedFailure)).toBe(true);
    });

    async function dismissedFailure(): Promise<ReturnType<typeof useTaskDock>> {
      set(activities, refresh(ActivityStatus.RUNNING));
      const docked = dock();
      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      docked.acknowledge(refreshId);
      await nextTick();
      return docked;
    }

    it('should go away once everything is dismissed and it sits collapsed and untouched long enough, and not before', async () => {
      const { dismissed, state } = await dismissedFailure();

      await vi.advanceTimersByTimeAsync(9000);
      expect(get(state)).toBe(DockState.DISMISSED);

      await vi.advanceTimersByTimeAsync(1000);
      expect(get(state)).toBeUndefined();
      expect(get(dismissed)).toEqual([]);
    });

    it('should hold off going away while the dismissed dock is hovered, and wait the full time again once it is left', async () => {
      const { holdInteraction, state } = await dismissedFailure();

      await vi.advanceTimersByTimeAsync(9000);
      holdInteraction(true);
      await nextTick();
      await vi.advanceTimersByTimeAsync(60000);
      expect(get(state)).toBe(DockState.DISMISSED);

      holdInteraction(false);
      await nextTick();
      await vi.advanceTimersByTimeAsync(9000);
      expect(get(state)).toBe(DockState.DISMISSED);

      await vi.advanceTimersByTimeAsync(1000);
      expect(get(state)).toBeUndefined();
    });

    it('should never go away while the dismissed dock\'s panel is open', async () => {
      const { modelExpanded, state } = await dismissedFailure();

      set(modelExpanded, true);
      await nextTick();
      await vi.advanceTimersByTimeAsync(60000);

      expect(get(state)).toBe(DockState.DISMISSED);
    });

    it('should clear a failure on its own once the job is rerun', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      await transition(refresh(ActivityStatus.RUNNING));

      expect(get(state)).toBe(DockState.WORKING);

      await transition(refresh(ActivityStatus.COMPLETE));

      expect(get(state)).toBe(DockState.DONE);
    });

    it('should report an acknowledged job again when a later run of it fails', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, state } = dock();

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      acknowledge(refreshId);
      await transition(refresh(ActivityStatus.RUNNING));
      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));

      expect(get(state)).toBe(DockState.FAILED);
    });

    it('should keep a run the user cancelled as an outcome until it is dismissed', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { acknowledge, finished, state } = dock();

      await transition(refresh(ActivityStatus.CANCELLED));
      await vi.advanceTimersByTimeAsync(60000);

      expect(get(state)).toBe(DockState.DONE);
      expect(get(finished).map(root => root.id)).toEqual([refreshId]);

      acknowledge(refreshId);

      expect(get(state)).toBe(DockState.DISMISSED);
    });

    it('should summarize only the latest run, not the jobs of the one before', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      const prices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status);
      set(activities, [csvImport(ActivityStatus.RUNNING)]);
      const { finished } = dock();

      await transition([csvImport(ActivityStatus.COMPLETE)]);
      await endBatch();
      await transition([csvImport(ActivityStatus.COMPLETE), prices(ActivityStatus.RUNNING)]);
      await transition([csvImport(ActivityStatus.COMPLETE), prices(ActivityStatus.COMPLETE)]);

      expect(get(finished).map(root => root.kind)).toEqual([ActivityKind.PRICES]);
    });

    it('should keep a run\'s outcome when more work starts within a second of it, as the same batch', async () => {
      const csvImport = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'csv-import', status);
      const prices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status);
      set(activities, [csvImport(ActivityStatus.RUNNING)]);
      const { finished } = dock();

      await transition([csvImport(ActivityStatus.COMPLETE)]);
      await vi.advanceTimersByTimeAsync(50);
      await transition([csvImport(ActivityStatus.COMPLETE), prices(ActivityStatus.RUNNING)]);
      await transition([csvImport(ActivityStatus.COMPLETE), prices(ActivityStatus.COMPLETE)]);

      expect(get(finished).map(root => root.kind)).toHaveLength(2);
      expect(get(finished).map(root => root.kind)).toEqual(expect.arrayContaining([ActivityKind.CSV_IMPORT, ActivityKind.PRICES]));
    });
  });

  describe('the panel', () => {
    beforeEach(() => {
      vi.useFakeTimers();
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it('should close once the work goes idle with nothing to report, as when it leaves the ledger', async () => {
      set(activities, [activity(ActivityKind.HISTORY_SYNC, 'refresh', ActivityStatus.RUNNING)]);
      const { modelExpanded } = dock();
      set(modelExpanded, true);

      set(activities, []);
      await nextTick();
      await vi.advanceTimersByTimeAsync(1000);

      expect(get(modelExpanded)).toBe(false);
    });

    it('should stay open over a clean run\'s outcome once the work goes idle, however long it is left', async () => {
      set(activities, [activity(ActivityKind.HISTORY_SYNC, 'refresh', ActivityStatus.RUNNING)]);
      const { modelExpanded } = dock();
      set(modelExpanded, true);

      set(activities, [activity(ActivityKind.HISTORY_SYNC, 'refresh', ActivityStatus.COMPLETE)]);
      await nextTick();
      await vi.advanceTimersByTimeAsync(60000);

      expect(get(modelExpanded)).toBe(true);
    });

    it('should stay open while work is still active', async () => {
      const { modelExpanded } = dock();
      set(modelExpanded, true);

      set(activities, [activity(ActivityKind.HISTORY_SYNC, 'refresh', ActivityStatus.RUNNING)]);
      await nextTick();
      await vi.advanceTimersByTimeAsync(1000);

      expect(get(modelExpanded)).toBe(true);
    });

    it('should report a failure of work that pauses for a moment between stages once, after the last stage', async () => {
      const balances = (status: ActivityStatus): Activity => activity(ActivityKind.CSV_IMPORT, 'balances', status);
      const prices = (status: ActivityStatus): Activity => activity(ActivityKind.PRICES, 'latest', status);
      set(showSummary, true);
      set(activities, [balances(ActivityStatus.RUNNING)]);
      const { modelExpanded } = dock();

      await transition([balances(ActivityStatus.FAILED)]);
      await vi.advanceTimersByTimeAsync(50);
      expect(get(modelExpanded)).toBe(false);

      await transition([balances(ActivityStatus.FAILED), prices(ActivityStatus.RUNNING)]);
      await transition([balances(ActivityStatus.FAILED), prices(ActivityStatus.COMPLETE)]);
      await endBatch();

      expect(get(modelExpanded)).toBe(true);
    });

    it('should stay open over failures once the work goes idle', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { modelExpanded } = dock();
      set(modelExpanded, true);

      await transition(refresh(ActivityStatus.COMPLETE, ActivityStatus.FAILED));
      await vi.advanceTimersByTimeAsync(1000);

      expect(get(modelExpanded)).toBe(true);
    });
  });

  describe('background tasks', () => {
    const backgroundTask = (status: ActivityStatus): Activity => activity(ActivityKind.BACKGROUND_TASK, 'db_upload:3', status);

    beforeEach(() => {
      vi.useFakeTimers();
      set(showSummary, true);
    });

    afterEach(() => {
      vi.useRealTimers();
    });

    it('should show the dock working while one runs', () => {
      set(activities, [backgroundTask(ActivityStatus.RUNNING)]);

      expect(get(dock().state)).toBe(DockState.WORKING);
    });

    it('should go away once it finishes cleanly, without reporting it', async () => {
      set(activities, [backgroundTask(ActivityStatus.RUNNING)]);
      const { finished, visible } = dock();

      await transition([backgroundTask(ActivityStatus.COMPLETE)]);
      await endBatch();

      expect(get(finished)).toEqual([]);
      expect(get(visible)).toBe(false);
    });

    it('should report its failure without opening the panel, even when it fails during a batch', async () => {
      set(activities, [...refresh(ActivityStatus.RUNNING), backgroundTask(ActivityStatus.RUNNING)]);
      const { failed, modelExpanded, state } = dock();

      await transition([...refresh(ActivityStatus.RUNNING), backgroundTask(ActivityStatus.FAILED)]);
      await transition([...refresh(ActivityStatus.COMPLETE), backgroundTask(ActivityStatus.FAILED)]);
      await endBatch();

      expect(get(state)).toBe(DockState.FAILED);
      expect(get(failed).map(root => root.kind)).toEqual([ActivityKind.BACKGROUND_TASK]);
      expect(get(modelExpanded)).toBe(false);
    });

    it('should report a failure that arrives already settled, as a held one does', async () => {
      const { failed } = dock();

      await transition([backgroundTask(ActivityStatus.FAILED)]);

      expect(get(failed).map(root => root.kind)).toEqual([ActivityKind.BACKGROUND_TASK]);
    });

    it('should not report a dismissed failure again', async () => {
      const { acknowledge, failed } = dock();
      await transition([backgroundTask(ActivityStatus.FAILED)]);
      const [root] = get(failed);
      assert(root);

      acknowledge(root.id);
      await transition([backgroundTask(ActivityStatus.FAILED), activity(ActivityKind.PRICES, 'latest', ActivityStatus.RUNNING)]);

      expect(get(failed)).toEqual([]);
    });

    /** A failed run of a background task, with the subtitle its row reads. */
    function failedRun(key: string, subtitle: ActivityText): Activity {
      return { ...activity(ActivityKind.BACKGROUND_TASK, key, ActivityStatus.FAILED), subtitle };
    }

    /** An attention-flagged skip of a background task, with the subtitle its row reads. */
    function flaggedRun(key: string, subtitle: ActivityText): Activity {
      return { ...activity(ActivityKind.BACKGROUND_TASK, key, ActivityStatus.SKIPPED), attention: true, subtitle };
    }

    const receipts = (run: number, chain: string, count: number): Activity => failedRun(
      `evm_receipts:${run}:${chain}`,
      { key: msg.$t('task_center.activity.background_task.evm_receipts'), params: { chain, count }, plural: count },
    );

    it('should keep only the latest failure of a task that fails on every run, whatever count it names', async () => {
      const { failed } = dock();

      await transition([receipts(3, 'eth', 500), receipts(4, 'optimism', 20)]);
      await transition([receipts(3, 'eth', 500), receipts(4, 'optimism', 20), receipts(9, 'eth', 512)]);

      expect(get(failed).map(root => root.id)).toEqual([receipts(4, 'optimism', 20).id, receipts(9, 'eth', 512).id]);
      expect(forgotten).toEqual([receipts(3, 'eth', 500).id]);
    });

    it('should keep the later of two failures of one task that arrive together, as a held one and a live one can', async () => {
      const upload = (run: number): Activity => failedRun(`db_upload:${run}`, { key: msg.$t('task_center.activity.background_task.db_upload') });
      const { failed } = dock();

      await transition([upload(12), upload(5)]);

      expect(get(failed).map(root => root.id)).toEqual([upload(12).id]);
    });

    it('should keep apart the failures of upkeep tasks, which only their backend name tells apart', async () => {
      const { failed } = dock();

      await transition([failedRun('other:3', 'Attempt connection to eth node A'), failedRun('other:4', 'Attempt connection to gnosis node B')]);

      expect(get(failed)).toHaveLength(2);
    });

    it('should keep apart the failures of two connections to one exchange', async () => {
      const history = (run: number, name: string): Activity => failedRun(`exchange_history:${run}:kraken`, { key: msg.$t('task_center.activity.background_task.exchange_history'), params: { name } });
      const { failed } = dock();

      await transition([history(3, 'main'), history(4, 'savings')]);

      expect(get(failed)).toHaveLength(2);
    });

    it('should report an attention-flagged skip in flagged without opening the panel', async () => {
      const stall = flaggedRun('cost_basis_stalled:1700000000', { key: msg.$t('task_center.activity.background_task.historical_balances') });
      set(activities, [...refresh(ActivityStatus.RUNNING), stall]);
      const { failed, flagged, modelExpanded, state } = dock();

      await transition([...refresh(ActivityStatus.COMPLETE), stall]);
      await endBatch();

      expect(get(state)).toBe(DockState.ATTENTION);
      expect(get(flagged).map(root => root.id)).toEqual([stall.id]);
      expect(get(failed)).toEqual([]);
      expect(get(modelExpanded)).toBe(false);
    });

    it('should supersede an older attention-flagged background row of the same row key', async () => {
      const stall = (since: number): Activity => flaggedRun(
        `cost_basis_stalled:${since}`,
        { key: msg.$t('task_center.activity.background_task.historical_balances') },
      );
      const { flagged } = dock();

      await transition([stall(1_700_000_000)]);
      await transition([stall(1_700_000_000), stall(1_700_003_600)]);

      expect(get(flagged).map(root => root.id)).toEqual([stall(1_700_003_600).id]);
      expect(forgotten).toEqual([stall(1_700_000_000).id]);
    });

    it('should keep a cost_basis_stalled row apart from a failed historical_balances task', async () => {
      const historicalBalances = failedRun(
        'historical_balances:5',
        { key: msg.$t('task_center.activity.background_task.historical_balances') },
      );
      const stall = flaggedRun(
        'cost_basis_stalled:1700000000',
        { key: msg.$t('task_center.activity.background_task.historical_balances') },
      );
      const { failed, flagged } = dock();

      await transition([historicalBalances, stall]);

      expect(get(failed).map(root => root.id)).toEqual([historicalBalances.id]);
      expect(get(flagged).map(root => root.id)).toEqual([stall.id]);
      expect(forgotten).toEqual([]);
    });

    it('should keep a dismissed cost_basis_stalled row dismissed when its reason updates in place', async () => {
      const stall = (reason: string): Activity => ({
        ...flaggedRun('cost_basis_stalled:1700000000', { key: msg.$t('task_center.activity.background_task.historical_balances') }),
        reason,
      });
      const { acknowledge, dismissed, flagged, modelExpanded, state } = dock();

      await transition([stall('rate limited')]);
      acknowledge(stall('rate limited').id);
      await transition([stall('network unreachable')]);

      expect(get(flagged)).toEqual([]);
      expect(get(dismissed)).toMatchObject([{ id: stall('network unreachable').id, reason: 'network unreachable' }]);
      expect(get(state)).toBe(DockState.DISMISSED);
      expect(get(modelExpanded)).toBe(false);
    });

    it('should drop the completed historical-balances trigger card once its background task takes over', async () => {
      const triggerId = makeActivityId(ActivityKind.HISTORICAL_BALANCES);
      const triggerRunning: Activity = {
        ...activity(ActivityKind.HISTORICAL_BALANCES, 'trigger', ActivityStatus.RUNNING),
        id: triggerId,
      };
      const triggerDone: Activity = {
        ...triggerRunning,
        status: ActivityStatus.COMPLETE,
      };
      const bgRunning: Activity = {
        ...activity(ActivityKind.BACKGROUND_TASK, 'bg', ActivityStatus.RUNNING),
        id: makeActivityId(ActivityKind.BACKGROUND_TASK, 'historical_balances', '7'),
      };

      set(activities, [triggerRunning]);
      const { finished } = dock();
      await transition([triggerDone, bgRunning]);

      expect(get(finished).map(root => root.id)).not.toContain(triggerId);

      await transition([triggerDone, { ...bgRunning, status: ActivityStatus.COMPLETE }]);
      expect(get(finished).map(root => root.id)).not.toContain(triggerId);
    });

    it('should not hold a user\'s batch open while it runs', async () => {
      set(activities, refresh(ActivityStatus.RUNNING));
      const { finished } = dock();

      await transition([...refresh(ActivityStatus.COMPLETE), backgroundTask(ActivityStatus.RUNNING)]);
      await endBatch();
      await transition([...refresh(ActivityStatus.COMPLETE), backgroundTask(ActivityStatus.COMPLETE)]);
      await transition([...refresh(ActivityStatus.COMPLETE), activity(ActivityKind.PRICES, 'latest', ActivityStatus.RUNNING)]);

      expect(get(finished).map(root => root.id)).not.toContain(refreshId);
    });
  });
});
