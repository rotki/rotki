<script setup lang="ts">
import type { PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import { PnlEventFilters } from '@/modules/history/pnl/pnl-filters';

const {
  disabled = false,
  filter,
  processing = false,
  stale = false,
  unruledEventsCount = 0,
} = defineProps<{
  disabled?: boolean;
  filter?: PnlSummaryFilter;
  /** A pass is running and has not reached this period yet. */
  processing?: boolean;
  stale?: boolean;
  unruledEventsCount?: number;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const eventsRoute = computed<ReturnType<typeof buildCostBasisEventsRoute>>(() =>
  buildCostBasisEventsRoute(filter ?? {}));
</script>

<template>
  <div
    v-if="processing"
    class="flex flex-col items-center justify-center gap-2 rounded-rui-card border border-rui-divider bg-rui-surface px-6 py-12 text-center"
    data-testid="pnl-processing-empty-state"
  >
    <RuiIcon
      name="lu-hourglass"
      size="32"
      class="text-rui-text-secondary"
    />
    <h2 class="text-base font-semibold text-rui-text">
      {{ t('history.pnl.empty.processing_title') }}
    </h2>
    <p class="max-w-md text-sm text-rui-text-secondary">
      {{ t('history.pnl.empty.processing_description') }}
    </p>
  </div>

  <div
    v-else-if="stale"
    class="flex flex-col items-center justify-center gap-2 rounded-rui-card border border-rui-divider bg-rui-surface px-6 py-12 text-center"
    data-testid="pnl-stale-empty-state"
  >
    <RuiIcon
      name="lu-refresh-cw"
      size="32"
      class="text-rui-text-secondary"
    />
    <h2 class="text-base font-semibold text-rui-text">
      {{ t('history.pnl.empty.stale_title') }}
    </h2>
    <p class="max-w-md text-sm text-rui-text-secondary">
      {{ t('history.pnl.empty.stale_description') }}
    </p>
  </div>

  <div
    v-else
    class="flex flex-col items-center justify-center gap-2 rounded-rui-card border border-rui-divider bg-rui-surface px-6 py-12 text-center"
    data-testid="pnl-empty-state"
  >
    <RuiIcon
      name="lu-file-spreadsheet"
      size="32"
      class="text-rui-text-secondary"
    />
    <h2 class="text-base font-semibold text-rui-text">
      {{ Object.keys(PnlEventFilters.parse(filter ?? {})).length > 0 ? t('history.pnl.empty.filtered') : t('history.pnl.empty.title') }}
    </h2>
    <p class="max-w-md text-sm text-rui-text-secondary">
      {{ t('history.pnl.empty.description') }}
    </p>
    <p
      v-if="unruledEventsCount > 0"
      class="max-w-md text-sm text-rui-warning"
      data-testid="pnl-empty-unruled-note"
    >
      {{ t('history.pnl.empty.unruled_note', { count: formatCount(unruledEventsCount) }, unruledEventsCount) }}
    </p>
    <PnlActionLink
      :to="eventsRoute"
      :disabled="disabled"
      size="sm"
      class="mt-1"
      data-testid="pnl-empty-inspect-events"
    >
      {{ t('history.pnl.empty.inspect_events') }}
    </PnlActionLink>
  </div>
</template>
