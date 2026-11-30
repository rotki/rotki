<script setup lang="ts">
import type { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { RuiButton, RuiCard, RuiCheckbox, RuiChip, RuiDialog, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useNotifications } from '@/modules/core/notifications/use-notifications';
import { ALL_PNL_EXPORT_FILES, DEFAULT_PNL_EXPORT_FILES, type PnlExportCounts, PnlExportFile } from '@/modules/history/pnl/types';
import { buildPnlExportFilename, usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { useInterop } from '@/modules/shell/app/use-electron-interop';

interface ExportFileMeta {
  descriptionKey: MessageKey;
  filename: string;
  optional?: boolean;
}

const open = defineModel<boolean>({ required: true });

const { exportCounts, fromTimestamp, method, periodLabel, periodSlug, profitCurrency, toTimestamp } = defineProps<{
  exportCounts: PnlExportCounts;
  profitCurrency: string;
  method: CostBasisMethod;
  periodLabel: string;
  periodSlug: string;
  fromTimestamp?: number;
  toTimestamp?: number;
}>();

const EXPORT_FILE_META: Record<PnlExportFile, ExportFileMeta> = {
  [PnlExportFile.PNL_EVENTS]: {
    descriptionKey: msg.$t('history.pnl.export.files.pnl_events.description'),
    filename: 'pnl_events.csv',
  },
  [PnlExportFile.LOT_DISPOSALS]: {
    descriptionKey: msg.$t('history.pnl.export.files.lot_disposals.description'),
    filename: 'lot_disposals.csv',
  },
  [PnlExportFile.SUMMARY]: {
    descriptionKey: msg.$t('history.pnl.export.files.summary.description'),
    filename: 'summary.csv',
  },
  [PnlExportFile.RULES_AND_SETTINGS]: {
    descriptionKey: msg.$t('history.pnl.export.files.rules_and_settings.description'),
    filename: 'rules_and_settings.csv',
  },
  [PnlExportFile.ACQUISITIONS_AND_TRANSFERS]: {
    descriptionKey: msg.$t('history.pnl.export.files.acquisitions_and_transfers.description'),
    filename: 'acquisitions_and_transfers.csv',
    optional: true,
  },
};

const { t } = useI18n({ useScope: 'global' });
const { notifyError, notifyInfo } = useNotifications();
const { appSession, openDirectory } = useInterop();
const { downloadPnlReport, exportPnlReportToDirectory } = usePnlReportApi();

const selectedFiles = ref<PnlExportFile[]>([...DEFAULT_PNL_EXPORT_FILES]);
const isExporting = ref<boolean>(false);

const selectedSet = computed<Set<PnlExportFile>>(() => new Set(get(selectedFiles)));
const periodSummary = computed<string>(() => `${periodLabel} · ${method.toUpperCase()} · ${profitCurrency}`);

const outputFilename = computed<string>(() => {
  const files = get(selectedFiles);
  if (files.length === 0)
    return '';

  return buildPnlExportFilename({
    files,
    method,
    periodSlug,
    profitCurrency,
  });
});

const exportButtonLabel = computed<string>(() => {
  if (appSession)
    return t('history.pnl.export.actions.export_to_directory');

  return get(selectedFiles).length === 1
    ? t('history.pnl.export.actions.download_csv')
    : t('history.pnl.export.actions.download_zip');
});

function isSelected(file: PnlExportFile): boolean {
  return get(selectedSet).has(file);
}

function toggleFile(file: PnlExportFile, checked: boolean): void {
  const next = new Set(get(selectedFiles));
  if (checked)
    next.add(file);
  else
    next.delete(file);

  set(selectedFiles, ALL_PNL_EXPORT_FILES.filter(candidate => next.has(candidate)));
}

async function handleExport(): Promise<void> {
  const files = get(selectedFiles);
  if (files.length === 0 || get(isExporting))
    return;

  if (appSession) {
    const directory = await openDirectory(t('common.select_directory'));
    if (!directory)
      return;

    set(isExporting, true);
    try {
      const response = await exportPnlReportToDirectory({
        directoryPath: directory,
        files,
        fromTimestamp,
        toTimestamp,
      });
      notifyInfo(
        t('history.pnl.export.success_title'),
        t('history.pnl.export.success_directory', { count: response.files.length, directory }),
      );
      set(open, false);
    }
    catch (error: unknown) {
      notifyError(t('history.pnl.export.error_title'), getErrorMessage(error));
    }
    finally {
      set(isExporting, false);
    }
    return;
  }

  set(isExporting, true);
  try {
    const result = await downloadPnlReport(
      { files, fromTimestamp, toTimestamp },
      get(outputFilename),
    );
    if (!result.success) {
      notifyError(t('history.pnl.export.error_title'), result.message ?? t('history.pnl.export.download_failed'));
      return;
    }
    set(open, false);
  }
  catch (error: unknown) {
    notifyError(t('history.pnl.export.error_title'), getErrorMessage(error));
  }
  finally {
    set(isExporting, false);
  }
}

watch(open, (isOpen) => {
  if (isOpen)
    set(selectedFiles, [...DEFAULT_PNL_EXPORT_FILES]);
});
</script>

<template>
  <RuiDialog
    v-model="open"
    max-width="640"
    :persistent="isExporting"
  >
    <RuiCard data-testid="pnl-export-dialog">
      <template #header>
        <div class="flex flex-col gap-0.5">
          <span>{{ t('history.pnl.export.title') }}</span>
          <span
            class="text-xs font-normal text-rui-text-secondary"
            data-testid="pnl-export-period-summary"
          >
            {{ periodSummary }}
          </span>
        </div>
      </template>

      <div class="flex flex-col gap-4">
        <p class="text-sm text-rui-text-secondary">
          {{ t('history.pnl.export.subtitle') }}
        </p>

        <div
          class="flex flex-col divide-y divide-rui-divider rounded-rui-card border border-rui-divider"
          data-testid="pnl-export-file-list"
        >
          <div
            v-for="file in ALL_PNL_EXPORT_FILES"
            :key="file"
            class="flex items-start gap-2.5 p-3"
            :data-testid="`pnl-export-row-${file}`"
          >
            <RuiCheckbox
              :model-value="isSelected(file)"
              :disabled="isExporting"
              color="primary"
              details="hidden"
              :aria-label="EXPORT_FILE_META[file].filename"
              :data-testid="`pnl-export-checkbox-${file}`"
              @update:model-value="toggleFile(file, $event)"
            />
            <div class="flex flex-1 flex-col gap-0.5 min-w-0">
              <div class="flex flex-wrap items-center gap-1.5">
                <span class="font-mono text-sm font-medium text-rui-text">
                  {{ EXPORT_FILE_META[file].filename }}
                </span>
                <RuiChip
                  v-if="EXPORT_FILE_META[file].optional"
                  size="xs"
                  variant="tonal"
                  color="grey"
                >
                  {{ t('history.pnl.export.optional') }}
                </RuiChip>
              </div>
              <span class="text-xs text-rui-text-secondary">
                {{ t(EXPORT_FILE_META[file].descriptionKey) }}
              </span>
            </div>
            <span
              class="shrink-0 text-xs font-medium text-rui-text-secondary tabular-nums whitespace-nowrap"
              :data-testid="`pnl-export-count-${file}`"
            >
              {{ t('history.pnl.export.rows_count', { count: exportCounts[file] }, exportCounts[file]) }}
            </span>
          </div>
        </div>

        <div
          v-if="selectedFiles.length > 0"
          class="flex items-center gap-2 rounded-lg bg-rui-grey-50 dark:bg-white/[0.04] px-3 py-2 text-xs text-rui-text-secondary"
          data-testid="pnl-export-output-info"
        >
          <RuiIcon
            :name="appSession ? 'lu-folder' : (selectedFiles.length > 1 ? 'lu-file-archive' : 'lu-file-spreadsheet')"
            size="16"
            class="shrink-0"
          />
          <span v-if="appSession">
            {{ t('history.pnl.export.electron_hint', { count: selectedFiles.length }, selectedFiles.length) }}
          </span>
          <span
            v-else
            class="font-mono truncate"
          >
            {{ outputFilename }}
          </span>
        </div>
      </div>

      <template #footer>
        <div class="grow" />
        <RuiButton
          variant="text"
          color="primary"
          :disabled="isExporting"
          data-testid="pnl-export-cancel"
          @click="open = false"
        >
          {{ t('common.actions.cancel') }}
        </RuiButton>
        <RuiButton
          color="primary"
          :disabled="selectedFiles.length === 0 || isExporting"
          :loading="isExporting"
          data-testid="pnl-export-submit"
          @click="handleExport()"
        >
          <template #prepend>
            <RuiIcon
              name="lu-file-down"
              size="18"
            />
          </template>
          {{ exportButtonLabel }}
        </RuiButton>
      </template>
    </RuiCard>
  </RuiDialog>
</template>
