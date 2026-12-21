<script setup lang="ts">
import { RuiCard, RuiSkeletonLoader, RuiTablePagination } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, onMounted, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import NftGalleryActions from '@/modules/balances/nft/NftGalleryActions.vue';
import NftGalleryEmptyState from '@/modules/balances/nft/NftGalleryEmptyState.vue';
import NftGalleryFilters from '@/modules/balances/nft/NftGalleryFilters.vue';
import NftGalleryGrid from '@/modules/balances/nft/NftGalleryGrid.vue';
import NftGalleryPremiumAlert from '@/modules/balances/nft/NftGalleryPremiumAlert.vue';
import { useNftGalleryData } from '@/modules/balances/nft/use-nft-gallery-data';
import { useNftGalleryFilters } from '@/modules/balances/nft/use-nft-gallery-filters';
import { useNftGalleryLayout } from '@/modules/balances/nft/use-nft-gallery-layout';
import { usePremium } from '@/modules/premium/use-premium';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

const { t } = useI18n({ useScope: 'global' });
const premium = usePremium();

const {
  error,
  fetchNfts,
  fetchPrices,
  limit,
  loading,
  nfts,
  perAccount,
  total,
} = useNftGalleryData();

const {
  availableAddresses,
  collections,
  items,
  modelSelectedAccounts,
  modelSelectedCollection,
  modelSortBy,
  modelSortDescending,
} = useNftGalleryFilters(nfts, perAccount);

const { firstLimit, paginationData, visibleNfts } = useNftGalleryLayout(items);

const noData = computed<boolean>(() =>
  get(visibleNfts).length === 0 && !(get(modelSelectedCollection) || get(modelSelectedAccounts).length > 0),
);

watch([firstLimit, modelSelectedAccounts, modelSelectedCollection], () => {
  set(paginationData, { ...get(paginationData), page: 1 });
});

onMounted(() => {
  startPromise(Promise.all([fetchPrices(), fetchNfts()]));
});
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.nfts')]">
    <template #buttons>
      <NftGalleryActions
        :loading="loading"
        @refresh="fetchNfts(true)"
      />
    </template>

    <div
      v-if="loading && visibleNfts.length === 0"
      class="grid sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5 gap-4"
      role="status"
      :aria-label="t('nft_gallery.loading')"
      data-testid="nft-gallery-skeleton"
    >
      <RuiCard
        v-for="index in 8"
        :key="index"
        no-padding
        class="overflow-hidden"
      >
        <div class="aspect-square">
          <RuiSkeletonLoader class="size-full rounded-none" />
        </div>
        <div class="p-4 flex flex-col gap-2">
          <RuiSkeletonLoader class="h-5 w-3/4" />
          <RuiSkeletonLoader class="h-4 w-1/2" />
          <RuiSkeletonLoader class="h-4 w-1/3 mt-3" />
        </div>
      </RuiCard>
    </div>
    <NftGalleryEmptyState
      v-else-if="noData"
      :error="error"
    />
    <div
      v-else
      class="flex flex-col gap-6"
    >
      <NftGalleryFilters
        v-model:selected-accounts="modelSelectedAccounts"
        v-model:selected-collection="modelSelectedCollection"
        v-model:sort-by="modelSortBy"
        v-model:sort-descending="modelSortDescending"
        :available-addresses="availableAddresses"
        :collections="collections"
      />

      <NftGalleryPremiumAlert
        :limit="limit"
        :premium="premium"
        :total="total"
      />

      <NftGalleryGrid :items="visibleNfts" />
      <div class="rounded-rui-card border border-rui-divider bg-rui-surface">
        <RuiTablePagination v-model="paginationData" />
      </div>
    </div>
  </TablePageLayout>
</template>
