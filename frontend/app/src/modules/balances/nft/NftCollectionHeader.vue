<script setup lang="ts">
import { Blockchain } from '@rotki/common';
import { RuiIcon } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { type NftCollectionSummary, useNftCollectionText } from '@/modules/balances/nft/use-nft-collections';
import HashLink from '@/modules/shell/components/HashLink.vue';

const { collection } = defineProps<{
  collection: NftCollectionSummary;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const { heldText, label } = useNftCollectionText(() => collection);

const heading = useTemplateRef<HTMLHeadingElement>('heading');

defineExpose({
  /** Moves focus to the collection's name, so that a keyboard or screen reader user lands in it. */
  focus: (): void => get(heading)?.focus({ preventScroll: true }),
});
</script>

<template>
  <div
    class="flex flex-col gap-1"
    data-testid="nft-collection-header"
  >
    <!-- Its two lines match the ones of NftGallerySummary, so that opening a collection moves nothing below. -->
    <div class="flex min-h-10 min-w-0 items-center gap-2">
      <h2
        ref="heading"
        tabindex="-1"
        class="text-h4 font-medium truncate min-w-0 outline-none"
        :title="label"
      >
        {{ label }}
      </h2>
      <HashLink
        class="shrink-0"
        :text="collection.address"
        :location="Blockchain.ETH"
        type="address"
        hide-text
      />
    </div>
    <div class="flex min-h-6 flex-wrap items-center gap-x-3 gap-y-1 text-body-2 text-rui-text-secondary">
      <FiatDisplay
        v-if="collection.value.gt(0)"
        class="text-body-1 font-bold text-rui-text"
        :value="collection.value"
      />
      <span v-else>
        {{ t('nft_gallery.no_price') }}
      </span>
      <span>
        {{ heldText }}
      </span>
      <span
        v-if="collection.shown < collection.nfts"
        class="flex items-center gap-1"
      >
        <RuiIcon
          name="lu-lock-keyhole"
          size="14"
          class="shrink-0"
        />
        {{ t('nft_gallery.collection.shown', { shown: formatCount(collection.shown), total: formatCount(collection.nfts) }) }}
      </span>
    </div>
  </div>
</template>
