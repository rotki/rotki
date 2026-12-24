import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { err, none, ok, type OptionType as Option, type ResultType as Result, some } from 'plainfp';
import { fromNullable, isSome, map as mapOption } from 'plainfp/option';
import { isErr, map as mapResult } from 'plainfp/result';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, ref, shallowReadonly, shallowRef, toValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { msg } from '@/message-key';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useHistoricalBalancesApi } from '@/modules/balances/api/use-historical-balances-api';
import { isActionable, type TaskError } from '@/modules/core/tasks/task-result';
import { balanceDivergenceActivity } from '@/modules/history/balances/historical-balances.activity';
import {
  type HistoricalBalanceDivergenceEvent,
  type HistoricalBalanceDivergencePayload,
  HistoricalBalanceDivergenceResponse,
} from '@/modules/history/balances/types';
import { HighlightTargetTypes, useHistoryEventNavigation } from '@/modules/history/events/use-history-event-navigation';
import { activityLabelFor } from '@/modules/task-center/activity-labels';
import { useNativeTask } from '@/modules/task-center/use-native-task';

export interface DivergenceBoundaryEvent {
  key: 'last_matching' | 'first_diverged';
  color: 'success' | 'warning';
  event: HistoricalBalanceDivergenceEvent;
}

interface DivergenceError {
  message: string;
}

interface UseBalanceDivergenceReturn {
  result: Readonly<Ref<HistoricalBalanceDivergenceResponse | undefined>>;
  loading: Readonly<Ref<boolean>>;
  error: Readonly<Ref<string | undefined>>;
  boundaries: ComputedRef<DivergenceBoundaryEvent[]>;
  summary: ComputedRef<string | undefined>;
  /** A diverged result's summary is only a probe count, so it belongs in the comparison's footer, not in its status. */
  summaryInFooter: ComputedRef<boolean>;
  find: (payload: HistoricalBalanceDivergencePayload) => Promise<void>;
  navigate: (event: HistoricalBalanceDivergenceEvent, asset: string) => void;
  clear: () => void;
}

/** Runs the balance divergence query as a task, exposing its state and the boundary events. */
export function useBalanceDivergence(
  initialResult?: MaybeRefOrGetter<HistoricalBalanceDivergenceResponse | undefined>,
): UseBalanceDivergenceReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { findHistoricalBalanceDivergence } = useHistoricalBalancesApi();
  const { submitTask } = useNativeTask();
  const { getAssetField } = useAssetInfoRetrieval();
  const { requestNavigation, setHighlightTarget } = useHistoryEventNavigation();

  const loading = shallowRef<boolean>(false);
  const result = shallowRef<HistoricalBalanceDivergenceResponse>();
  const error = ref<string>();
  let activeRequest = 0;

  const boundaries = computed<DivergenceBoundaryEvent[]>(() => {
    const current = get(result);
    if (!current)
      return [];

    const candidates = [
      mapOption(fromNullable(current.lastMatching), (event): DivergenceBoundaryEvent => ({
        color: 'success',
        event,
        key: 'last_matching',
      })),
      mapOption(fromNullable(current.firstDiverged), (event): DivergenceBoundaryEvent => ({
        color: 'warning',
        event,
        key: 'first_diverged',
      })),
    ];
    return candidates.filter(isSome).map(candidate => candidate.value);
  });

  const summary = computed<string | undefined>(() => {
    const current = get(result);
    if (!current)
      return undefined;

    if (current.status === 'no_divergence')
      return t('balance_divergence.no_divergence', { probes: current.probes.length });

    if (current.status === 'no_checkpoints')
      return t('balance_divergence.no_checkpoints');

    if (current.status === 'diverged_before_period')
      return t('balance_divergence.diverged_before_period');

    return t('balance_divergence.checked', { probes: current.probes.length });
  });

  const summaryInFooter = computed<boolean>(() => {
    const status = get(result)?.status;
    return get(boundaries).length > 0 && (status === 'diverged' || status === 'diverged_from_start');
  });

  function clear(): void {
    activeRequest += 1;
    set(loading, false);
    set(result, undefined);
    set(error, undefined);
  }

  function navigate(event: HistoricalBalanceDivergenceEvent, asset: string): void {
    if (!event.groupIdentifier || event.eventIdentifier === null || !asset)
      return;

    setHighlightTarget(HighlightTargetTypes.ACCOUNTING_EVENT, {
      groupIdentifier: event.groupIdentifier,
      identifier: event.eventIdentifier,
    });
    requestNavigation({
      assetFilter: asset,
      highlightedAccountingEvent: event.eventIdentifier,
      targetGroupIdentifier: event.groupIdentifier,
    });
  }

  /**
   * Folds the divergence task into a Result: `ok(some)` on a parsed response, `ok(none)` when the
   * task was cancelled or skipped (leave the panel untouched), and `err` for actionable failures
   * including an unparsable response.
   */
  async function run(
    payload: HistoricalBalanceDivergencePayload,
  ): Promise<Result<Option<HistoricalBalanceDivergenceResponse>, DivergenceError>> {
    const outcome = await submitTask<HistoricalBalanceDivergenceResponse>({
      id: balanceDivergenceActivity.id(payload),
      kind: balanceDivergenceActivity.kind,
      rerunnable: false,
      run: async ({ runTask }): Promise<Result<HistoricalBalanceDivergenceResponse, TaskError>> => mapResult(
        await runTask<HistoricalBalanceDivergenceResponse>(
          async () => findHistoricalBalanceDivergence(payload),
        ),
        value => HistoricalBalanceDivergenceResponse.parse(value),
      ),
      subtitle: activityLabelFor(msg.$t('task_center.activity.historical_balances.divergence'), { asset: getAssetField(payload.asset, 'symbol') }),
      title: t('task_center.group.historical_balances'),
    });

    if (!isErr(outcome))
      return ok(some(outcome.value));

    if (isActionable(outcome.error))
      return err({ message: outcome.error.message });

    return ok(none);
  }

  async function find(payload: HistoricalBalanceDivergencePayload): Promise<void> {
    const requestId = ++activeRequest;
    set(loading, true);
    set(error, undefined);

    const outcome = await run(payload);
    if (requestId !== activeRequest)
      return;

    set(loading, false);

    if (!outcome.ok) {
      set(error, outcome.error.message);
      return;
    }

    const found = outcome.value;
    if (found.some)
      set(result, found.value);
  }

  watchImmediate(() => toValue(initialResult), value => set(result, value));

  return {
    boundaries,
    clear,
    error: readonly(error),
    find,
    loading: readonly(loading),
    navigate,
    result: shallowReadonly(result),
    summary,
    summaryInFooter,
  };
}
