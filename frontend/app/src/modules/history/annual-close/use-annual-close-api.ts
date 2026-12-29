import { get } from '@vueuse/shared';
import { omit } from 'es-toolkit';
import { err, isErr, ok, type Result } from 'plainfp/result';
import { type ComputedRef, onScopeDispose, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { TASKS_TIMEOUT } from '@/modules/core/api/constants';
import { isRequestCancellation } from '@/modules/core/api/request-queue/is-request-cancellation';
import { api } from '@/modules/core/api/rotki-api';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { errorOf, isCancellation, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { PendingTaskSchema } from '@/modules/core/tasks/types';
import { useScramble } from '@/modules/settings/use-scramble';
import { useSetting } from '@/modules/settings/use-setting';
import { defineActivity } from '@/modules/task-center/core/activity-descriptor';
import { ActivityKind, useNativeTask } from '@/modules/task-center/use-native-task';
import { previewOnlyFields } from './annual-imports';
import { type AnnualDetail, AnnualDetailSchema, type AnnualInputs, type AnnualSummary, AnnualSummarySchema } from './types';

const endpoint = '/annual-close';
const calculation = defineActivity<void, readonly ['annual-close']>({
  key: () => ['annual-close'],
  kind: ActivityKind.OTHER,
});

interface AnnualCloseApi {
  list: () => Promise<AnnualSummary[]>;
  load: (identifier: number) => Promise<AnnualDetail>;
  calculate: (inputs: AnnualInputs) => Promise<AnnualDetail | undefined>;
  calculating: ComputedRef<boolean>;
  approve: (identifier: number) => Promise<AnnualDetail>;
  deleteDraft: (identifier: number) => Promise<void>;
  download: (revision: AnnualSummary) => Promise<void>;
}

export function useAnnualCloseApi(): AnnualCloseApi {
  const { t } = useI18n({ useScope: 'global' });
  const auth = useSessionAuthStore();
  const enabled = useSetting('annualCloseEnabled');
  const { scrambleData } = useScramble();
  const { submitTask, useIsActive } = useNativeTask();
  const calculating = useIsActive(calculation.kind, ...calculation.partsOf());

  let access: symbol | undefined = Symbol('annual export');
  watch([enabled, scrambleData, (): boolean => auth.logged, (): string => auth.username], () => {
    access = Symbol('annual export');
  }, { flush: 'sync' });
  onScopeDispose(() => {
    access = undefined;
  });

  async function list(): Promise<AnnualSummary[]> {
    return AnnualSummarySchema.array().parse(await api.get(endpoint));
  }

  async function load(identifier: number): Promise<AnnualDetail> {
    return AnnualDetailSchema.parse(await api.get(endpoint, { query: { identifier } }));
  }

  /** The global dock keeps the message after privacy mode changes. Only the form reads the cause. */
  function calculationFailure(cause: unknown): Result<never, TaskError> {
    return err(TaskFailed({ cause, message: t('history.annual_close.calculation_failed') }));
  }

  async function calculate(inputs: AnnualInputs): Promise<AnnualDetail | undefined> {
    const outcome = await submitTask<AnnualDetail>({
      id: calculation.id(),
      interruptible: false,
      kind: calculation.kind,
      rerunnable: false,
      run: async ({ runTask }) => {
        try {
          const result = await runTask<unknown>(async () =>
            PendingTaskSchema.parse(await api.put(endpoint, { ...omit(inputs, previewOnlyFields), asyncQuery: true })));
          if (isErr(result))
            return isCancellation(result.error) ? result : calculationFailure(errorOf(result.error));
          return ok(AnnualDetailSchema.parse(result.value));
        }
        catch (error: unknown) {
          return calculationFailure(error);
        }
      },
      subtitle: String(inputs.year),
      title: t('history.annual_close.title'),
      userStarted: true,
    });

    if (isErr(outcome)) {
      if (isCancellation(outcome.error))
        return undefined;
      throw errorOf(outcome.error);
    }

    return outcome.value;
  }

  async function approve(identifier: number): Promise<AnnualDetail> {
    const origin = access;
    try {
      return AnnualDetailSchema.parse(await api.post(endpoint, { identifier }, { timeout: TASKS_TIMEOUT }));
    }
    catch (error: unknown) {
      const cause = error instanceof Error ? error.cause : undefined;
      if (!origin || origin !== access || isRequestCancellation(error)
        || ![error, cause].some(item => (item instanceof Error || item instanceof DOMException) && item.name === 'TimeoutError')) {
        throw error;
      }

      const current = await load(identifier);
      if (origin === access && current.identifier === identifier && current.approved)
        return current;
      throw error;
    }
  }

  async function deleteDraft(identifier: number): Promise<void> {
    await api.delete<boolean>(endpoint, { body: { identifier } });
  }

  async function download({ identifier, year }: AnnualSummary): Promise<void> {
    const origin = access;
    if (!origin || !auth.logged || !get(enabled) || get(scrambleData))
      return;
    const blob = await api.fetchBlob(`${endpoint}/${identifier}/export`, { method: 'GET' });
    if (origin === access)
      downloadFileByBlob(blob, `rotki_annual_close_${year}_${identifier}.zip`);
  }

  return { approve, calculate, calculating, deleteDraft, download, list, load };
}
