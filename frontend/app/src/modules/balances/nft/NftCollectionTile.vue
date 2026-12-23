<script setup lang="ts">
import { RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import NftMedia from '@/modules/balances/nft/NftMedia.vue';
import { type NftCollectionSummary, useNftCollectionText } from '@/modules/balances/nft/use-nft-collections';

const { collection } = defineProps<{
  collection: NftCollectionSummary;
}>();

const emit = defineEmits<{
  open: [address: string];
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const { heldText, label } = useNftCollectionText(() => collection);

/** Only past the plan limit does the plan show part of a collection. */
const isPartial = computed<boolean>(() => collection.shown < collection.nfts);

const hasValue = computed<boolean>(() => collection.value.gt(0));

const sharePercent = computed<string>(() => {
  const percent = collection.share * 100;
  return percent > 0 && percent < 1 ? '<1' : percent.toFixed(0);
});
</script>

<template>
  <button
    type="button"
    class="group flex w-full items-center gap-3 overflow-hidden p-2 sm:p-0 rounded-rui-card border border-default bg-rui-surface text-left outline-none transition-colors hover:border-rui-primary focus-visible:ring-2 focus-visible:ring-rui-primary sm:flex-col sm:items-stretch sm:gap-0"
    :aria-label="t('nft_gallery.collection.open', { name: label })"
    data-testid="nft-collection-tile"
    :data-collection="collection.address"
    @click="emit('open', collection.address)"
  >
    <div class="size-14 shrink-0 overflow-hidden rounded-md sm:size-auto sm:rounded-none">
      <NftMedia
        v-if="collection.cover"
        :item="collection.cover"
        compact
      />
      <div
        v-else
        class="flex aspect-square w-full flex-col items-center justify-center gap-2 bg-rui-grey-100 dark:bg-rui-grey-800 text-rui-text-secondary"
        data-testid="nft-collection-locked-cover"
      >
        <RuiIcon
          name="lu-lock-keyhole"
          size="20"
        />
      </div>
    </div>
    <div class="flex min-w-0 flex-1 flex-col gap-0.5 py-2 pr-3 sm:p-4">
      <div
        class="truncate text-body-1 font-medium"
        :title="label"
      >
        {{ label }}
      </div>
      <FiatDisplay
        v-if="hasValue"
        class="text-h6 font-bold"
        :value="collection.value"
      />
      <span
        v-else
        class="text-body-1 leading-8 text-rui-text-secondary"
      >
        {{ t('nft_gallery.no_price') }}
      </span>
      <div class="truncate text-caption text-rui-text-secondary">
        {{ heldText }}
      </div>
      <div
        v-if="isPartial"
        class="flex items-center gap-1 text-caption text-rui-text-secondary"
        data-testid="nft-collection-partial"
      >
        <RuiIcon
          name="lu-lock-keyhole"
          size="12"
          class="shrink-0"
        />
        {{ t('nft_gallery.collection.shown', { shown: formatCount(collection.shown), total: formatCount(collection.nfts) }) }}
      </div>
      <div
        v-if="hasValue"
        class="mt-auto flex items-center gap-2 pt-2"
        :aria-label="t('nft_gallery.collection.share', { share: sharePercent })"
      >
        <div class="h-1 flex-1 overflow-hidden rounded-full bg-rui-grey-200 dark:bg-rui-grey-700">
          <div
            class="h-full rounded-full bg-rui-primary"
            :style="{ width: `${collection.share * 100}%` }"
          />
        </div>
        <span class="text-caption text-rui-text-secondary">{{ t('nft_gallery.collection.percent', { share: sharePercent }) }}</span>
      </div>
    </div>
  </button>
</template>
