<script setup lang="ts">
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import PnlAccountingPresets from '@/modules/history/pnl/components/PnlAccountingPresets.vue';
import PnlExportAction from '@/modules/history/pnl/components/PnlExportAction.vue';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';

/** The report's page-level actions: its settings, a recalculation and the CSV export. */
const { filter, processing = false, summary, updating = false } = defineProps<{
  filter?: PnlSummaryFilter;
  processing?: boolean;
  summary?: PnlReportSummary;
  updating?: boolean;
}>();

const emit = defineEmits<{
  'preset-applied': [];
  'recalculate': [];
}>();

const { t } = useI18n({ useScope: 'global' });

const recalculateQuestion = computed<InstanceType<typeof ConfirmPopover>['$props']['question']>(() => ({
  confirmLabel: t('history.pnl.actions.recalculate'),
  message: t('history.pnl.actions.recalculate_confirm_message'),
  title: t('history.pnl.actions.recalculate_confirm_title'),
  tone: 'warning',
}));
</script>

<template>
  <PnlAccountingPresets
    :processing="processing"
    @applied="emit('preset-applied')"
  />

  <ConfirmPopover
    :question="recalculateQuestion"
    @confirm="emit('recalculate')"
  >
    <template #activator="{ attrs }">
      <RuiButton
        variant="outlined"
        color="primary"
        :loading="processing"
        :disabled="processing"
        data-testid="pnl-recalculate-button"
        v-bind="attrs"
      >
        <template #prepend>
          <RuiIcon name="lu-refresh-ccw" />
        </template>
        {{ t('history.pnl.actions.recalculate') }}
      </RuiButton>
    </template>
  </ConfirmPopover>

  <PnlExportAction
    :summary="summary"
    :filter="filter"
    :processing="processing"
    :updating="updating"
  />

  <RuiTooltip :open-delay="400">
    <template #activator>
      <RouterLink
        #default="{ href, navigate }"
        :to="{ name: '/settings/accounting/' }"
        custom
      >
        <RuiButton
          tag="a"
          :href="href"
          variant="text"
          icon
          class="text-rui-text-secondary!"
          :aria-label="t('history.pnl.actions.accounting_settings')"
          data-testid="pnl-accounting-settings-button"
          @click="navigate($event)"
        >
          <RuiIcon name="lu-settings" />
        </RuiButton>
      </RouterLink>
    </template>
    {{ t('history.pnl.actions.accounting_settings') }}
  </RuiTooltip>
</template>
