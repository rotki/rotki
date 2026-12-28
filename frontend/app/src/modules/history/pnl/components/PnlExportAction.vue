<script setup lang="ts">
import { RuiButton, RuiIcon, RuiMenu, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';
import PnlExportPanel from '@/modules/history/pnl/components/PnlExportPanel.vue';
import { formatUtcRangeLabel } from '@/modules/history/pnl/pnl-period';
import { PnlExportFile, type PnlReportSummary, type PnlSummaryFilter } from '@/modules/history/pnl/types';

/** Opens the CSV export beside its button, or says why the report on screen cannot be exported yet. */
const { filter, processing = false, summary, updating = false } = defineProps<{
  /** The period of the report on screen, which can lag the selected one while it updates. */
  filter?: PnlSummaryFilter;
  processing?: boolean;
  /** The report on screen; absent while there is none to export. */
  summary?: PnlReportSummary;
  updating?: boolean;
}>();

const { locale, t } = useI18n({ useScope: 'global' });

const menuOpen = shallowRef<boolean>(false);
const exporting = shallowRef<boolean>(false);

/** The backend refuses an export while any of the history is stale, whatever the period. */
const blockedReason = computed<string | undefined>(() => {
  if (processing)
    return t('history.pnl.export.blocked_processing');
  if (summary?.health.stale)
    return t('history.pnl.export.blocked_stale');
  if (summary && summary.totals.numEvents === 0 && summary.exportCounts[PnlExportFile.ACQUISITIONS_AND_TRANSFERS] === 0)
    return t('history.pnl.export.blocked_empty');
  if (updating)
    return t('history.pnl.updating');
  return undefined;
});

/** Named after the dates the export sends, not the period selected above it. */
const periodLabel = computed<string>(() =>
  formatUtcRangeLabel(filter?.fromTimestamp, filter?.toTimestamp, get(locale))
  ?? t('history.pnl.period.all_time_utc'));

const disabled = computed<boolean>(() => !summary || !filter || get(blockedReason) !== undefined);
</script>

<template>
  <RuiMenu
    v-model="menuOpen"
    lazy
    role="dialog"
    :menu-label="t('history.pnl.export.title')"
    :persistent="exporting"
    :persist-on-activator-click="exporting"
    :close-on-content-click="false"
    :class-names="{ menu: 'w-120 max-w-[calc(100vw-2rem)]' }"
    :options="{ placement: 'bottom-end' }"
  >
    <template #activator="{ attrs }">
      <RuiTooltip
        :disabled="!blockedReason"
        :open-delay="200"
      >
        <template #activator>
          <RuiButton
            color="primary"
            :disabled="disabled"
            data-testid="pnl-export-button"
            v-bind="attrs"
          >
            <template #prepend>
              <RuiIcon name="lu-file-down" />
            </template>
            {{ t('common.actions.export_csv') }}
          </RuiButton>
        </template>
        {{ blockedReason }}
      </RuiTooltip>
    </template>

    <PnlExportPanel
      v-if="summary && filter"
      v-model:exporting="exporting"
      :blocked-reason="blockedReason"
      :export-counts="summary.exportCounts"
      :filter="filter"
      :from-timestamp="filter.fromTimestamp"
      :method="summary.method"
      :period-label="periodLabel"
      :profit-currency="summary.profitCurrency"
      :to-timestamp="filter.toTimestamp"
      @close="menuOpen = false"
    />
  </RuiMenu>
</template>
