<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import type { GalleryNft } from '@/modules/assets/nfts';
import { RuiButton, RuiButtonGroup, RuiCard, RuiIcon, RuiSkeletonLoader, RuiTablePagination } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, nextTick, onMounted, shallowRef, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import NftCollectionHeader from '@/modules/balances/nft/NftCollectionHeader.vue';
import NftCollectionTile from '@/modules/balances/nft/NftCollectionTile.vue';
import NftGalleryActions from '@/modules/balances/nft/NftGalleryActions.vue';
import NftGalleryEmptyState from '@/modules/balances/nft/NftGalleryEmptyState.vue';
import NftGalleryFilters from '@/modules/balances/nft/NftGalleryFilters.vue';
import NftGalleryGrid from '@/modules/balances/nft/NftGalleryGrid.vue';
import NftGallerySummary from '@/modules/balances/nft/NftGallerySummary.vue';
import { hiddenValue, type NftCollectionSummary, useNftCollections } from '@/modules/balances/nft/use-nft-collections';
import { useNftGalleryData } from '@/modules/balances/nft/use-nft-gallery-data';
import { type NftSortKey, useNftGalleryFilters } from '@/modules/balances/nft/use-nft-gallery-filters';
import { useNftGalleryLayout } from '@/modules/balances/nft/use-nft-gallery-layout';
import { useNftOpenCollection } from '@/modules/balances/nft/use-nft-open-collection';
import TablePageLayout from '@/modules/shell/layout/TablePageLayout.vue';

type NftGalleryView = 'collections' | 'nfts';

const { t } = useI18n({ useScope: 'global' });

const {
  collections: holdings,
  error,
  fetchNfts,
  fetchPrices,
  loading,
  nfts,
  perAccount,
} = useNftGalleryData();

const { close, open, openCollection } = useNftOpenCollection();

const view = shallowRef<NftGalleryView>('collections');

const {
  accountItems,
  availableAddresses,
  items: sortedItems,
  modelSelectedAccounts,
  modelSortBy,
  modelSortDescending,
} = useNftGalleryFilters(nfts, perAccount);

const selectedAddresses = computed<string[]>(() => get(modelSelectedAccounts).map(({ address }) => address));

const { collections, totals } = useNftCollections(holdings, accountItems, selectedAddresses, modelSortBy, modelSortDescending);

/**
 * A link, or a change of the selected accounts, can name a collection that the selected accounts
 * don't hold. That opens nothing and filters nothing, so the lists never narrow to it unseen.
 */
const currentCollection = computed<NftCollectionSummary | undefined>(() => {
  const address = get(openCollection);
  return address ? get(collections).find(collection => collection.address === address) : undefined;
});

/** The NFTs to list: those of the open collection, or all of the selected accounts. */
const items = computed<GalleryNft[]>(() => {
  const address = get(currentCollection)?.address;
  return address ? get(sortedItems).filter(({ collection }) => collection.address === address) : get(sortedItems);
});

const showCollections = computed<boolean>(() => get(view) === 'collections' && !get(currentCollection));

const sortKeys = computed<NftSortKey[]>(() =>
  get(view) === 'collections' || get(currentCollection) ? ['value', 'name'] : ['value', 'name', 'collection'],
);

/** The NFTs that the plan leaves out of what is listed, which the last page sums up in one tile. */
const locked = computed<{ count: number; value: BigNumber } | undefined>(() => {
  const held = get(currentCollection) ?? get(totals);
  const count = held.nfts - held.shown;
  return count > 0 ? { count, value: hiddenValue(held, get(items)) } : undefined;
});

/** Only the incoming content fades: the outgoing one leaves at once, so the two never stack. */
const fadeIn = {
  enterActiveClass: 'transition-opacity duration-200 ease-out motion-reduce:transition-none',
  enterFromClass: 'opacity-0',
  leaveActiveClass: 'hidden',
} as const;

const { firstLimit, paginationData, visibleNfts } = useNftGalleryLayout(items);

const isLastPage = computed<boolean>(() => {
  const { limit, page, total } = get(paginationData);
  return page * limit >= total;
});

const noData = computed<boolean>(() => get(holdings).length === 0 && get(nfts).length === 0);

watch([firstLimit, modelSelectedAccounts, openCollection, view], () => {
  set(paginationData, { ...get(paginationData), page: 1 });
});

watch(sortKeys, (keys) => {
  if (!keys.includes(get(modelSortBy)))
    set(modelSortBy, 'value');
});

const header = useTemplateRef<InstanceType<typeof NftCollectionHeader>>('header');
const collectionsGrid = useTemplateRef<HTMLElement>('collectionsGrid');
const nftList = useTemplateRef<HTMLElement>('nftList');

/** The collection the user opened from a tile, whose tile gets focus back when they return. */
const openedFromTile = shallowRef<string>();

function openCollectionView(address: string): void {
  set(openedFromTile, address);
  startPromise(open(address));
}

function closeCollectionView(): void {
  startPromise(close());
}

/**
 * Keeps keyboard focus where the user is: on the collection's name once it opens, and on its tile
 * once they return. An opened collection starts at the top. The return leaves the offset to the
 * scroll restoration of Back, which puts the collections where they were left.
 */
watch(() => get(currentCollection)?.address, async (address, previous) => {
  if (address && address === get(openedFromTile)) {
    await nextTick();
    // The route changes only its query, so the router leaves the offset of the collections in place.
    document.body.scrollTo({ behavior: 'instant', top: 0 });
    get(header)?.focus();
  }
  else if (!address && previous && previous === get(openedFromTile)) {
    set(openedFromTile, undefined);
    await nextTick();
    get(collectionsGrid)
      ?.querySelector<HTMLElement>(`[data-collection="${previous}"]`)
      ?.focus({ preventScroll: true });
  }
});

/** A new page starts at the top of the grid, even when the pager below it was the last thing in view. */
watch(() => get(paginationData).page, async () => {
  await nextTick();
  const list = get(nftList);
  if (!list)
    return;
  const offset = list.getBoundingClientRect().top - document.body.getBoundingClientRect().top;
  if (offset < 0)
    document.body.scrollBy({ behavior: 'instant', top: offset - 16 });
});

onMounted(() => {
  startPromise(Promise.all([fetchPrices(), fetchNfts()]));
});
</script>

<template>
  <TablePageLayout :title="[t('navigation_menu.nfts')]">
    <template
      v-if="currentCollection"
      #title
    >
      <RuiButton
        variant="text"
        size="sm"
        class="-ml-2"
        data-testid="nft-collection-back"
        @click="closeCollectionView()"
      >
        <template #prepend>
          <RuiIcon
            name="lu-arrow-left"
            size="16"
          />
        </template>
        {{ t('nft_gallery.collection.back') }}
      </RuiButton>
    </template>
    <template #buttons>
      <NftGalleryActions
        :loading="loading"
        @refresh="fetchNfts(true)"
      />
    </template>

    <div
      v-if="loading && noData"
      class="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5 gap-3 sm:gap-4"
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
      <Transition v-bind="fadeIn">
        <NftCollectionHeader
          v-if="currentCollection"
          :key="currentCollection.address"
          ref="header"
          :collection="currentCollection"
        />
        <NftGallerySummary
          v-else
          :totals="totals"
        />
      </Transition>

      <NftGalleryFilters
        v-model:selected-accounts="modelSelectedAccounts"
        v-model:sort-by="modelSortBy"
        v-model:sort-descending="modelSortDescending"
        :available-addresses="availableAddresses"
        :sort-keys="sortKeys"
      >
        <RuiButtonGroup
          v-if="!currentCollection"
          v-model="view"
          color="primary"
          variant="outlined"
          size="sm"
          required
          data-testid="nft-gallery-view"
        >
          <RuiButton
            model-value="collections"
            :aria-pressed="view === 'collections'"
          >
            {{ t('nft_gallery.view.collections') }}
          </RuiButton>
          <RuiButton
            model-value="nfts"
            :aria-pressed="view === 'nfts'"
          >
            {{ t('nft_gallery.view.nfts') }}
          </RuiButton>
        </RuiButtonGroup>
      </NftGalleryFilters>

      <Transition v-bind="fadeIn">
        <div
          v-if="showCollections"
          key="collections"
        >
          <div
            v-if="collections.length > 0"
            ref="collectionsGrid"
            class="grid gap-2 sm:grid-cols-2 sm:gap-4 md:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5"
            data-testid="nft-collections"
          >
            <NftCollectionTile
              v-for="collection in collections"
              :key="collection.address"
              :collection="collection"
              @open="openCollectionView($event)"
            />
          </div>
          <div
            v-else
            class="min-h-[40vh] flex justify-center items-center text-rui-text-secondary text-h6"
            role="status"
          >
            {{ t('nft_gallery.empty_filter') }}
          </div>
        </div>
        <div
          v-else
          :key="`nfts-${currentCollection?.address ?? ''}`"
          ref="nftList"
          class="flex flex-col gap-6"
        >
          <NftGalleryGrid
            :items="visibleNfts"
            :hide-collection="!!currentCollection"
            :locked="isLastPage ? locked : undefined"
          />
          <div
            v-if="items.length > 0"
            class="rounded-rui-card border border-rui-divider bg-rui-surface"
          >
            <RuiTablePagination
              v-model="paginationData"
              :per-page-label="t('nft_gallery.per_page')"
            />
          </div>
        </div>
      </Transition>
    </div>
  </TablePageLayout>
</template>
