<script setup lang="ts">
import type { SourceKind } from '@/modules/dashboard/holdings/core/holdings-types';
import { useElementBounding, useElementSize, useSessionStorage } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { computed, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import HistoryDeltaCell from '@/modules/balances/components/HistoryDeltaCell.vue';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { provideHistoryView } from '@/modules/balances/view/balance-view';
import { useBalanceView } from '@/modules/balances/view/use-balance-view';
import { useBalanceViewData } from '@/modules/balances/view/use-balance-view-data';
import { useDynamicMessages } from '@/modules/core/messaging/use-dynamic-messages';
import DashboardAssetTable from '@/modules/dashboard/DashboardAssetTable.vue';
import DynamicMessageDisplay from '@/modules/dashboard/DynamicMessageDisplay.vue';
import DashboardLocations from '@/modules/dashboard/holdings/components/DashboardLocations.vue';
import NftBalanceTable from '@/modules/dashboard/NftBalanceTable.vue';
import OverallBalances from '@/modules/dashboard/OverallBalances.vue';
import { Module, useModuleEnabled } from '@/modules/session/use-module-enabled';
import { DashboardTableType } from '@/modules/settings/types/frontend-settings';
import PoolTable from './liquidity-pools/PoolTable.vue';

const Type = DashboardTableType;

/** A source kind picked in the legend, which narrows the location tiles. */
const selectedKind = ref<SourceKind>();

const dashboardWidth = ref<number>(0);
const dashboardRef = useTemplateRef<HTMLElement>('dashboardRef');
const floatingRef = useTemplateRef<HTMLElement>('floatingRef');

const { t } = useI18n({ useScope: 'global' });
const { activeDashboardMessages } = useDynamicMessages();
const { available: viewAvailable, isHistory } = useBalanceView();
provideHistoryView(isHistory);
const { balances: aggregatedBalances, comparable, comparisons, liabilities: aggregatedLiabilities, liabilitiesHeld, liabilityComparisons } = useBalanceViewData(isHistory);

const { enabled: nftEnabled } = useModuleEnabled(Module.NFTS);

const { width } = useElementSize(dashboardRef);
const { height: floatingHeight } = useElementBounding(floatingRef);

/**
 * The tables keep their loading bar for the whole first load, also while the header shows a cached
 * total: their rows are on screen either way, and the bar says the values may still move.
 */
const { firstLoadSettled } = storeToRefs(useBalanceRefreshState());
const isAnyLoading = computed<boolean>(() => !get(firstLoadSettled));
const dismissedMessage = useSessionStorage('rotki.messages.dash.dismissed', false);

const paddingTop = computed<number>(() => get(floatingHeight) || 0);
const showDynamicMessage = computed<boolean>(() => get(activeDashboardMessages).length > 0 && !get(dismissedMessage));

watch(floatingHeight, (newHeight, oldHeight) => {
  const diff = newHeight - oldHeight;
  if (diff === 0) {
    return;
  }

  const scrollElement = document.documentElement.scrollTop > 0 ? document.documentElement : document.body;
  const currentScroll = scrollElement.scrollTop;
  const originalBehavior = scrollElement.style.scrollBehavior;

  scrollElement.style.scrollBehavior = 'auto';
  scrollElement.scrollTop = currentScroll + diff;

  requestAnimationFrame(() => {
    scrollElement.style.scrollBehavior = originalBehavior;
  });
});

watch(width, (newWidth) => {
  set(dashboardWidth, newWidth);
});
</script>

<template>
  <div
    ref="dashboardRef"
    class="pb-6"
    data-testid="dashboard"
  >
    <div
      ref="floatingRef"
      class="fixed z-rui-floating top-14 md:top-16 shadow-xs overflow-hidden"
      :style="{ width: `${dashboardWidth}px` }"
    >
      <DynamicMessageDisplay
        v-if="showDynamicMessage"
        :messages="activeDashboardMessages"
        @dismiss="dismissedMessage = true"
      />
    </div>
    <div
      class="container"
      :style="{ paddingTop: `${paddingTop}px` }"
    >
      <div class="flex flex-wrap gap-6">
        <div class="w-full">
          <OverallBalances v-model:selected-kind="selectedKind" />
        </div>
        <DashboardLocations
          v-model:selected-kind="selectedKind"
          class="w-full"
        />
      </div>
      <DashboardAssetTable
        class="mt-8"
        :title="t('common.assets')"
        :table-type="Type.ASSETS"
        :loading="isAnyLoading"
        :balances="aggregatedBalances"
        :show-comparison="viewAvailable && comparable"
      >
        <template #comparison="{ row }">
          <HistoryDeltaCell
            :asset="row.asset"
            :is-collection-parent="!!row.breakdown"
            :comparison="comparisons.get(row.asset)"
          />
        </template>
      </DashboardAssetTable>
      <PoolTable class="mt-8" />
      <DashboardAssetTable
        v-if="liabilitiesHeld"
        id="dashboard-liabilities"
        class="mt-8"
        :table-type="Type.LIABILITIES"
        :title="t('dashboard.liabilities.title')"
        :loading="isAnyLoading"
        :balances="aggregatedLiabilities"
        :show-comparison="viewAvailable && comparable"
      >
        <template #comparison="{ row }">
          <HistoryDeltaCell
            :asset="row.asset"
            :comparison="liabilityComparisons.get(row.asset)"
          />
        </template>
      </DashboardAssetTable>
      <NftBalanceTable
        v-if="nftEnabled"
        id="nft-balance-table-section"
        data-testid="nft-balance-table"
        class="mt-8"
      />
    </div>
  </div>
</template>
