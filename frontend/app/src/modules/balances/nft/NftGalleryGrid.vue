<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import type { GalleryNft } from '@/modules/assets/nfts';
import { useI18n } from 'vue-i18n';
import NftGalleryItem from '@/modules/balances/nft/NftGalleryItem.vue';
import NftLockedTile from '@/modules/balances/nft/NftLockedTile.vue';

const { hideCollection = false } = defineProps<{
  items: GalleryNft[];
  /** Leaves the collection off the cards, for an open collection. */
  hideCollection?: boolean;
  /** The NFTs past the plan limit, shown as one tile after the last card. */
  locked?: { count: number; value: BigNumber };
}>();

const emit = defineEmits<{ 'metadata-updated': [] }>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div
    v-if="items.length === 0 && !locked"
    class="min-h-[60vh] flex justify-center items-center text-rui-text-secondary text-h6"
    role="status"
    :aria-label="t('nft_gallery.empty_filter')"
  >
    {{ t('nft_gallery.empty_filter') }}
  </div>
  <div
    v-else
    class="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-4 2xl:grid-cols-5 gap-3 sm:gap-4"
    role="grid"
    :aria-label="t('nft_gallery.grid')"
  >
    <div
      v-for="item in items"
      :key="item.tokenIdentifier"
      class="min-w-0"
      role="gridcell"
    >
      <NftGalleryItem
        :item="item"
        :hide-collection="hideCollection"
        @metadata-updated="emit('metadata-updated')"
      />
    </div>
    <div
      v-if="locked"
      class="min-w-0"
      role="gridcell"
    >
      <NftLockedTile
        :count="locked.count"
        :value="locked.value"
      />
    </div>
  </div>
</template>
