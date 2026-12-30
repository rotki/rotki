<script setup lang="ts">
import type { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { RuiButton, RuiCheckbox, RuiChip, RuiIcon } from '@rotki/ui-library';
import { useElementBounding, useWindowSize } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, onBeforeUnmount, ref, shallowRef, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useNotifications } from '@/modules/core/notifications/use-notifications';
import { ALL_PNL_EXPORT_FILES, DEFAULT_PNL_EXPORT_FILES, type PnlExportCounts, PnlExportFile, type PnlSummaryFilter } from '@/modules/history/pnl/types';
import { buildPnlExportFilename, usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { useInterop } from '@/modules/shell/app/use-electron-interop';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

interface ExportFileMeta {
  descriptionKey: MessageKey;
  optional?: boolean;
}

/** Whether an export is under way, so the surface holding this can refuse to close over it. */
const isExporting = defineModel<boolean>('exporting', { default: false });

const { blockedReason, exportCounts, filter, fromTimestamp, method, periodLabel, profitCurrency, toTimestamp } = defineProps<{
  /** Why the report on screen cannot be exported right now, for example while it updates. */
  blockedReason?: string;
  exportCounts: PnlExportCounts;
  filter?: PnlSummaryFilter;
  profitCurrency: string;
  method: CostBasisMethod;
  periodLabel: string;
  fromTimestamp?: number;
  toTimestamp?: number;
}>();

/** Asks to close: the export is done, or the user gave up on it. */
const emit = defineEmits<{
  close: [];
}>();

const EXPORT_FILE_META: Record<PnlExportFile, ExportFileMeta> = {
  [PnlExportFile.PNL_EVENTS]: {
    descriptionKey: msg.$t('history.pnl.export.files.pnl_events.description'),
  },
  [PnlExportFile.LOT_DISPOSALS]: {
    descriptionKey: msg.$t('history.pnl.export.files.lot_disposals.description'),
  },
  [PnlExportFile.SUMMARY]: {
    descriptionKey: msg.$t('history.pnl.export.files.summary.description'),
  },
  [PnlExportFile.RULES_AND_SETTINGS]: {
    descriptionKey: msg.$t('history.pnl.export.files.rules_and_settings.description'),
  },
  [PnlExportFile.ACQUISITIONS_AND_TRANSFERS]: {
    descriptionKey: msg.$t('history.pnl.export.files.acquisitions_and_transfers.description'),
    optional: true,
  },
};

const { t } = useI18n({ useScope: 'global' });
const { formatMethod } = useCostBasisMethod();
const { formatCount } = useCountFormatter();
const { notifyInfo } = useNotifications();
const { appSession, openDirectory } = useInterop();
const { downloadPnlReport, exportPnlReportToDirectory } = usePnlReportApi();

const root = useTemplateRef<HTMLElement>('root');
const { top } = useElementBounding(root);
const { height: windowHeight } = useWindowSize();

/** Fits the panel below its top edge, so the actions stay on screen in a short window. */
const maxHeight = computed<string | undefined>(() => {
  const available = get(windowHeight) - get(top) - 16;
  return get(top) > 0 && available > 0 ? `${available}px` : undefined;
});

const selectedSet = ref<Set<PnlExportFile>>(new Set(DEFAULT_PNL_EXPORT_FILES));
/** Why the last export failed, shown beside the actions so it stays in view wherever the list is scrolled. */
const failure = shallowRef<string>();

const selectedFiles = computed<PnlExportFile[]>(() =>
  ALL_PNL_EXPORT_FILES.filter(candidate => get(selectedSet).has(candidate)));

const periodSummary = computed<string>(() => `${periodLabel} · ${formatMethod(method)} · ${profitCurrency}`);

const outputFilename = computed<string>(() => {
  const files = get(selectedFiles);
  if (files.length === 0)
    return '';

  return buildPnlExportFilename({
    files,
    fromTimestamp,
    method,
    profitCurrency,
    toTimestamp,
  });
});

const exportButtonLabel = computed<string>(() => {
  if (appSession)
    return t('history.pnl.export.actions.export_to_directory');

  return get(selectedFiles).length === 1
    ? t('history.pnl.export.actions.download_csv')
    : t('history.pnl.export.actions.download_zip');
});

function toggleFile(file: PnlExportFile, checked: boolean): void {
  const next = new Set(get(selectedSet));
  if (checked)
    next.add(file);
  else
    next.delete(file);
  set(selectedSet, next);
}

async function handleExport(): Promise<void> {
  const files = get(selectedFiles);
  if (files.length === 0 || get(isExporting) || blockedReason)
    return;

  let directory: string | undefined;
  if (appSession) {
    directory = await openDirectory(t('common.select_directory'));
    if (!directory)
      return;
  }

  set(isExporting, true);
  set(failure, undefined);
  try {
    if (directory) {
      const response = await exportPnlReportToDirectory({
        ...filter,
        directoryPath: directory,
        files,
        fromTimestamp,
        toTimestamp,
      });
      notifyInfo(
        t('history.pnl.export.success_title'),
        t('history.pnl.export.success_directory', { count: response.files.length, directory }, response.files.length),
      );
      emit('close');
      return;
    }

    const result = await downloadPnlReport(
      { ...filter, files, fromTimestamp, toTimestamp },
      get(outputFilename),
    );
    if (!result.success) {
      set(failure, result.message || t('history.pnl.export.download_failed'));
      return;
    }
    emit('close');
  }
  catch (error: unknown) {
    set(failure, getErrorMessage(error));
  }
  finally {
    set(isExporting, false);
  }
}

// Once unmounted, the panel can no longer report that its export ended.
onBeforeUnmount(() => set(isExporting, false));
</script>

<template>
  <div
    ref="root"
    class="flex flex-col gap-3 p-4"
    :style="{ maxHeight }"
    data-testid="pnl-export-panel"
  >
    <div class="flex flex-col gap-0.5 shrink-0">
      <span class="font-medium text-rui-text">{{ t('history.pnl.export.title') }}</span>
      <span
        class="text-xs text-rui-text-secondary"
        data-testid="pnl-export-period-summary"
      >
        {{ periodSummary }}
      </span>
    </div>

    <div
      class="flex flex-col gap-3 min-h-0 overflow-y-auto"
      data-testid="pnl-export-body"
    >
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
          class="flex items-start justify-between gap-2.5 p-3"
          :data-testid="`pnl-export-row-${file}`"
        >
          <RuiCheckbox
            :model-value="selectedSet.has(file)"
            :disabled="isExporting"
            color="primary"
            details="hidden"
            class="flex-1 min-w-0"
            :data-testid="`pnl-export-checkbox-${file}`"
            @update:model-value="toggleFile(file, $event)"
          >
            <span class="flex flex-wrap items-center gap-1.5 font-mono text-sm font-medium text-rui-text">
              {{ `${file}.csv` }}
              <RuiChip
                v-if="EXPORT_FILE_META[file].optional"
                size="xs"
                variant="tonal"
                color="grey"
                class="font-sans"
              >
                {{ t('common.optional') }}
              </RuiChip>
            </span>
            <span class="block mt-0.5 text-xs text-rui-text-secondary">
              {{ t(EXPORT_FILE_META[file].descriptionKey) }}
            </span>
          </RuiCheckbox>
          <span
            class="shrink-0 text-xs font-medium text-rui-text-secondary tabular-nums whitespace-nowrap"
            :data-testid="`pnl-export-count-${file}`"
          >
            {{ t('history.pnl.export.rows_count', { count: formatCount(exportCounts[file]) }, exportCounts[file]) }}
          </span>
        </div>
      </div>

      <div
        v-if="selectedFiles.length > 0"
        class="flex items-center gap-2 rounded-lg bg-rui-grey-50 dark:bg-rui-grey-900 px-3 py-2 text-xs text-rui-text-secondary"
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

    <FailureStrip
      v-if="failure"
      :title="t('history.pnl.export.error_title')"
      :failure="failure"
      class="shrink-0"
      data-testid="pnl-export-error"
    />

    <p
      v-if="blockedReason"
      class="shrink-0 text-xs text-rui-text-secondary"
      data-testid="pnl-export-blocked"
    >
      {{ blockedReason }}
    </p>

    <div class="flex justify-end gap-2 shrink-0">
      <RuiButton
        variant="text"
        color="primary"
        :disabled="isExporting"
        data-testid="pnl-export-cancel"
        @click="emit('close')"
      >
        {{ t('common.actions.cancel') }}
      </RuiButton>
      <RuiButton
        color="primary"
        :disabled="selectedFiles.length === 0 || isExporting || !!blockedReason"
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
    </div>
  </div>
</template>
