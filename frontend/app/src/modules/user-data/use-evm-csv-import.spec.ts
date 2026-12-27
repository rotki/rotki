import type { ActivityContext, NativeActivitySpec, RunBackendTask, TaskOutcome } from '@/modules/task-center/use-native-task';
import type { useImportDataApi } from '@/modules/user-data/use-import-data-api';
import { createMock } from '@test/utils/create-mock';
import { withSetup } from '@test/utils/with-setup';
import { get, set } from '@vueuse/shared';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, ref } from 'vue';
import { TaskFailed } from '@/modules/core/tasks/task-result';
import { publishActivityDetail, useActivityDetail } from '@/modules/task-center/use-activity-detail';
import { csvImportActivity, evmCsvSubject } from './csv-import.activity';
import { type EvmImportReport, useEvmCsvImport } from './use-evm-csv-import';
import '@test/i18n';

const running = ref<boolean>(false);
const runTask = vi.fn<RunBackendTask>();
const submitTask = vi.fn<(spec: NativeActivitySpec<EvmImportReport>) => Promise<TaskOutcome<EvmImportReport>>>();
const importEvmTransactions = vi.fn<ReturnType<typeof useImportDataApi>['importEvmTransactions']>();

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): object => ({ submitTask, useIsActive: () => running }),
}));
vi.mock('@/modules/task-center/use-task-orchestrator', () => ({
  useTaskOrchestrator: (): object => ({
    useActivity: () => computed(() => ({ steps: { current: 25, total: 40 } })),
  }),
}));
vi.mock('@/modules/user-data/use-import-data-api', () => ({
  useImportDataApi: (): object => ({ importEvmTransactions }),
}));

const payload = { address: '0x1111111111111111111111111111111111111111', evmChain: 'base', files: [new File(['x'], 'one.csv')] };
const report: EvmImportReport = {
  failedHashes: [],
  fetched: 2,
  files: [{
    duplicates: 0,
    errors: [],
    explorer: 'blockscout',
    failed: 0,
    imported: 2,
    invalid: 0,
    kind: 'internal',
    limit: null,
    rows: 2,
    skipped: 0,
  }],
  pendingHashes: [],
  protectedHashes: [],
  uniqueHashes: 2,
};

describe('useEvmCsvImport', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    set(running, false);
    useActivityDetail().resetDetails();
    submitTask.mockImplementation(async spec => spec.run(createMock<ActivityContext>({ runTask })));
  });

  it('should submit one user-started activity with the selected address, chain and files', async () => {
    runTask.mockResolvedValue(ok(report));
    const { result } = withSetup(useEvmCsvImport);
    expect(await result.importFiles(payload)).toEqual(ok(report));
    expect(submitTask).toHaveBeenCalledWith(expect.objectContaining({
      id: 'csv-import:evm_transactions',
      rerunnable: false,
      userStarted: true,
    }));
    const [start] = runTask.mock.calls[0];
    await start();
    expect(importEvmTransactions).toHaveBeenCalledExactlyOnceWith(payload);
  });

  it('should report the phase only while the matching import is active', () => {
    const { result: { progress } } = withSetup(useEvmCsvImport);
    set(running, true);
    expect(get(progress)).toBe('');
    publishActivityDetail(csvImportActivity, evmCsvSubject, { phase: 'fetching' });
    expect(get(progress)).toBe('import_data.evm.fetching::25, 40');
    publishActivityDetail(csvImportActivity, evmCsvSubject, { phase: 'decoding' });
    expect(get(progress)).toBe('import_data.evm.decoding::25, 40');
    set(running, false);
    expect(get(progress)).toBe('');
  });

  it('should reject a malformed report or one that cannot be matched to the files', async () => {
    const { result } = withSetup(useEvmCsvImport);
    for (const value of [true, { ...report, files: [] }, { ...report, fetched: -1 }]) {
      runTask.mockResolvedValue(ok(value));
      expect(await result.importFiles(payload)).toEqual(err(TaskFailed({ message: 'import_data.evm.invalid_result' })));
    }
  });

  it('should pass through a backend failure', async () => {
    const error = TaskFailed({ message: 'The address is no longer tracked' });
    runTask.mockResolvedValue(err(error));
    const { result } = withSetup(useEvmCsvImport);
    expect(await result.importFiles(payload)).toEqual(err(error));
  });
});
