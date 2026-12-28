import { get } from '@vueuse/shared';
import { err, isErr, ok, type Result } from 'plainfp/result';
import { computed, type ComputedRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { z } from 'zod';
import { type TaskError, TaskFailed } from '@/modules/core/tasks/task-result';
import { readActivityDetail } from '@/modules/task-center/use-activity-detail';
import { useNativeTask } from '@/modules/task-center/use-native-task';
import { useTaskOrchestrator } from '@/modules/task-center/use-task-orchestrator';
import { csvImportActivity, evmCsvSubject } from '@/modules/user-data/csv-import.activity';
import { type EvmImportPayload, useImportDataApi } from '@/modules/user-data/use-import-data-api';

const count = z.number().int().nonnegative();
const EvmImportResult = z.object({
  failedHashes: z.array(z.string()),
  fetched: count,
  files: z.array(z.object({
    duplicates: count,
    errors: z.array(z.string()),
    explorer: z.enum(['etherscan', 'blockscout', '']),
    failed: count,
    imported: count,
    invalid: count,
    kind: z.enum(['transactions', 'tokens', 'internal', 'nfts', '']),
    limit: count.nullable(),
    rows: count,
    skipped: count,
  })),
  pendingHashes: z.array(z.string()),
  protectedHashes: z.array(z.string()),
  uniqueHashes: count,
});

export type EvmImportReport = z.infer<typeof EvmImportResult>;

interface UseEvmCsvImportReturn {
  readonly importFiles: (payload: EvmImportPayload) => Promise<Result<EvmImportReport, TaskError>>;
  readonly loading: ComputedRef<boolean>;
  readonly progress: ComputedRef<string>;
}

export function useEvmCsvImport(): UseEvmCsvImportReturn {
  const { t } = useI18n({ useScope: 'global' });
  const { submitTask, useIsActive } = useNativeTask();
  const { useActivity } = useTaskOrchestrator();
  const { importEvmTransactions } = useImportDataApi();

  const parts = csvImportActivity.partsOf(evmCsvSubject);
  const loading = useIsActive(csvImportActivity.kind, ...parts);
  const activity = useActivity(csvImportActivity.kind, ...parts);
  const detail = readActivityDetail(csvImportActivity, evmCsvSubject);
  const progress = computed<string>(() => {
    const steps = get(activity)?.steps;
    if (!get(loading) || !steps || !get(detail))
      return '';

    return get(detail)?.phase === 'fetching'
      ? t('import_data.evm.fetching', { current: steps.current, total: steps.total })
      : t('import_data.evm.decoding', { current: steps.current, total: steps.total });
  });

  async function importFiles(payload: EvmImportPayload): Promise<Result<EvmImportReport, TaskError>> {
    return submitTask<EvmImportReport>({
      id: csvImportActivity.id(evmCsvSubject),
      kind: csvImportActivity.kind,
      rerunnable: false,
      userStarted: true,
      run: async ({ runTask }): Promise<Result<EvmImportReport, TaskError>> => {
        const response = await runTask<unknown>(async () => importEvmTransactions(payload));
        if (isErr(response))
          return response;

        const parsed = EvmImportResult.safeParse(response.value);
        if (!parsed.success || parsed.data.files.length !== payload.files.length)
          return err(TaskFailed({ message: t('import_data.evm.invalid_result') }));

        return ok(parsed.data);
      },
      title: t('import_data.evm.task'),
    });
  }

  return { importFiles, loading, progress };
}
