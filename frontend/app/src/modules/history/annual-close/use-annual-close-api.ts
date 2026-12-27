import type { ComputedRef } from 'vue';
import { omit } from 'es-toolkit';
import { err, isErr, ok, type Result } from 'plainfp/result';
import { useI18n } from 'vue-i18n';
import { api } from '@/modules/core/api/rotki-api';
import { downloadFileByBlob } from '@/modules/core/common/file/download';
import { errorOf, isCancellation, type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { PendingTaskSchema } from '@/modules/core/tasks/types';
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
  download: (revision: AnnualSummary) => Promise<void>;
}

export function useAnnualCloseApi(): AnnualCloseApi {
  const { t } = useI18n({ useScope: 'global' });
  const { submitTask, useIsActive } = useNativeTask();
  const calculating = useIsActive(calculation.kind, ...calculation.partsOf());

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
    return AnnualDetailSchema.parse(await api.post(endpoint, { identifier }));
  }

  async function download({ identifier, year }: AnnualSummary): Promise<void> {
    const blob = await api.fetchBlob(`${endpoint}/${identifier}/export`, { method: 'GET' });
    downloadFileByBlob(blob, `rotki_annual_close_${year}_${identifier}.zip`);
  }

  return { approve, calculate, calculating, download, list, load };
}
