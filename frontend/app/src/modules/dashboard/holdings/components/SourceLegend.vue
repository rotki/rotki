<script setup lang="ts">
import { RuiIcon, RuiSkeletonLoader } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useIsHistoryView } from '@/modules/balances/view/balance-view';
import AddSourceMenu from '@/modules/dashboard/holdings/components/AddSourceMenu.vue';
import {
  ExtraKind,
  type HoldingsSummary,
  type LegendJump,
  type SourceKind,
  type SourceTotal,
} from '@/modules/dashboard/holdings/core/holdings-types';
import { SOURCE_KIND_COLOR } from '@/modules/dashboard/holdings/source-kind-style';
import { useSourceKindLabel } from '@/modules/dashboard/holdings/use-source-kind-label';
import PercentageDisplay from '@/modules/shell/components/display/PercentageDisplay.vue';

const { loading = false, selectedKind, summary } = defineProps<{
  summary: HoldingsSummary;
  selectedKind?: SourceKind;
  loading?: boolean;
}>();

const emit = defineEmits<{
  select: [kind: SourceKind | undefined];
  jump: [target: LegendJump];
}>();

const { t } = useI18n({ useScope: 'global' });

const kindLabel = useSourceKindLabel();
const isHistory = useIsHistoryView();

/** What an excluded row holds instead of a value: the kind is only in the view not on show. */
const excludedLabel = computed<string>(() => (get(isHistory) ? t('balance_view.not_in_history') : t('balance_view.only_in_history')));

const LOADING_ROWS = 4;

function sharePercent(source: SourceTotal): string {
  return source.share.multipliedBy(100).toFixed(2);
}

function choose(source: SourceTotal): void {
  if (source.kind === ExtraKind.NFT)
    emit('jump', 'nft');
  else
    emit('select', selectedKind === source.kind ? undefined : source.kind);
}
</script>

<template>
  <ul
    class="grid"
    :aria-busy="loading"
    data-testid="dashboard-source-legend"
  >
    <template v-if="loading && summary.sources.length === 0">
      <li
        v-for="row in LOADING_ROWS"
        :key="row"
        class="py-1"
      >
        <RuiSkeletonLoader class="h-5" />
      </li>
    </template>
    <template v-else>
      <li
        v-for="source in summary.sources"
        :key="source.kind"
      >
        <button
          type="button"
          class="grid grid-cols-[10px_1fr_auto_4.5rem] items-center gap-2.5 w-full px-1.5 py-1 rounded-sm text-left text-sm hover:bg-rui-grey-100 dark:hover:bg-rui-grey-800 focus-visible:focus-ring"
          :class="{ 'bg-rui-primary/10!': selectedKind === source.kind, 'text-rui-text-secondary': source.excluded }"
          :aria-pressed="source.kind === ExtraKind.NFT ? undefined : selectedKind === source.kind"
          :data-kind="source.kind"
          data-testid="dashboard-source-legend-row"
          @click="choose(source)"
        >
          <span
            class="size-2.5 rounded-xs"
            :class="SOURCE_KIND_COLOR[source.kind]"
          />
          <span class="flex items-center gap-1 truncate">
            {{ kindLabel(source.kind) }}
            <RuiIcon
              v-if="source.kind === ExtraKind.NFT"
              name="lu-arrow-down"
              size="14"
              class="text-rui-text-secondary"
            />
          </span>
          <span
            v-if="source.excluded"
            class="col-span-2 text-right text-xs leading-5 text-rui-text-secondary"
            data-testid="dashboard-source-legend-row-excluded"
          >
            {{ excludedLabel }}
          </span>
          <template v-else-if="source.loading">
            <RuiSkeletonLoader
              class="h-4 w-20 justify-self-end"
              data-testid="dashboard-source-legend-row-loading"
            />
            <RuiSkeletonLoader class="h-3 w-10 justify-self-end" />
          </template>
          <template v-else>
            <FiatDisplay
              class="text-right"
              :value="source.value"
            />
            <span
              v-if="loading"
              class="text-right text-xs text-rui-text-secondary"
              data-testid="dashboard-source-partial"
            >
              {{ t('dashboard.holdings.partial') }}
            </span>
            <PercentageDisplay
              v-else-if="!summary.loading"
              class="text-rui-text-secondary text-xs"
              justify="end"
              :value="sharePercent(source)"
            />
          </template>
        </button>
      </li>
      <li
        v-if="!loading && (!summary.liabilities.isZero() || summary.liabilitiesExcluded)"
        class="border-t border-default mt-1 pt-1"
      >
        <button
          type="button"
          class="grid grid-cols-[10px_1fr_auto_4.5rem] items-center gap-2.5 w-full px-1.5 py-1 rounded-sm text-left text-sm hover:bg-rui-grey-100 dark:hover:bg-rui-grey-800 focus-visible:focus-ring"
          data-testid="dashboard-source-legend-liabilities"
          @click="emit('jump', 'liabilities')"
        >
          <span />
          <span class="flex items-center gap-1">
            {{ t('dashboard.liabilities.title') }}
            <RuiIcon
              name="lu-arrow-down"
              size="14"
              class="text-rui-text-secondary"
            />
          </span>
          <span
            v-if="summary.liabilities.isZero() && summary.liabilitiesExcluded"
            class="col-span-2 text-right text-xs leading-5 text-rui-text-secondary"
            data-testid="dashboard-source-legend-liabilities-excluded"
          >
            {{ excludedLabel }}
          </span>
          <template v-else>
            <FiatDisplay
              class="text-right"
              :value="summary.liabilities.negated()"
            />
            <span />
          </template>
        </button>
      </li>
      <li v-if="!loading && summary.emptyKinds.length > 0">
        <AddSourceMenu />
      </li>
    </template>
  </ul>
</template>
