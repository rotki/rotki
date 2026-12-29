<script setup lang="ts">
import { BigNumber } from '@rotki/common';
import { RuiCard, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useAmountDisplaySettings, useScrambledValue } from '@/modules/assets/amount-display';
import { AssetAmountDisplay, FiatDisplay } from '@/modules/assets/amount-display/components';
import { canRetryNftMetadata, type GalleryNft } from '@/modules/assets/nfts';
import NftMedia from '@/modules/balances/nft/NftMedia.vue';
import NftMetadataRetry from '@/modules/balances/nft/NftMetadataRetry.vue';
import NftPriceSourceLabel from '@/modules/balances/nft/NftPriceSourceLabel.vue';
import ExternalLink from '@/modules/shell/components/ExternalLink.vue';
import IconLink from '@/modules/shell/components/IconLink.vue';

const { hideCollection = false, item } = defineProps<{
  item: GalleryNft;
  /** Inside an open collection, which already names it above the cards. */
  hideCollection?: boolean;
}>();

const emit = defineEmits<{ 'metadata-updated': [] }>();

const { t } = useI18n({ useScope: 'global' });

const name = computed<string | null>(() => item.name || item.collection.name);

/** More than one is only possible for an ERC1155 token, whose prices are of one. */
const isMany = computed<boolean>(() => item.amount.gt(1));

const { shouldShowAmount } = useAmountDisplaySettings();

const { scrambledValue } = useScrambledValue({ value: () => item.amount });

/** Hidden and scrambled as the other amounts are, and whole, since a part of an NFT would give the scrambling away. */
const amount = computed<string>(() => BigNumber.max(get(scrambledValue).integerValue(), 2).toFormat());

const hasPrice = computed<boolean>(() => !item.price.isZero() || !item.priceInAsset.isZero());
</script>

<template>
  <RuiCard
    no-padding
    class="h-full overflow-hidden"
    :class-names="{ content: 'h-full flex flex-col' }"
  >
    <!-- The link lies over the media instead of around it, so the media's button to allow a domain is no part of it. -->
    <div class="relative">
      <NftMedia
        :item="item"
        allow-approval
      />
      <ExternalLink
        v-if="item.externalLink"
        :url="item.externalLink"
        class="absolute inset-0"
        :aria-label="name ?? undefined"
        custom
        data-testid="nft-external-link"
      />
      <span
        v-if="isMany"
        class="absolute top-2 right-2 rounded-full bg-black/70 px-2 text-caption font-medium text-white"
        :class="{ blur: !shouldShowAmount }"
        :aria-label="t('nft_gallery.amount', { amount })"
        data-testid="nft-amount"
      >
        {{ t('nft_gallery.amount_badge', { amount }) }}
      </span>
    </div>
    <div class="p-4 flex flex-col flex-1 min-w-0">
      <RuiTooltip
        :options="{ placement: 'top' }"
        :open-delay="400"
        :class-names="{ tooltip: 'max-w-80' }"
        class="block truncate text-body-1 font-medium"
      >
        <template #activator>
          {{ name }}
        </template>
        {{ name }}
      </RuiTooltip>
      <div
        v-if="!hideCollection"
        class="truncate text-body-2 text-rui-text-secondary min-h-5"
        data-testid="nft-card-collection"
      >
        {{ item.collection.name }}
      </div>
      <NftMetadataRetry
        v-if="canRetryNftMetadata(item.metadataStatus)"
        :identifier="item.tokenIdentifier"
        @updated="emit('metadata-updated')"
      />
      <div class="mt-auto pt-4 flex items-end justify-between gap-2">
        <div
          v-if="hasPrice"
          class="flex flex-col min-w-0"
        >
          <FiatDisplay
            class="font-medium"
            :value="item.value"
          />
          <div class="flex flex-wrap items-center gap-x-1 text-body-2 text-rui-text-secondary">
            <AssetAmountDisplay
              :amount="item.priceInAsset"
              :asset="item.priceAsset"
            />
            <span v-if="isMany">{{ t('nft_gallery.each') }}</span>
          </div>
          <NftPriceSourceLabel
            v-if="item.priceSource"
            :source="item.priceSource"
          />
        </div>
        <span
          v-else
          class="text-body-2 text-rui-text-secondary"
          data-testid="nft-no-price"
        >
          {{ t('nft_gallery.no_price') }}
        </span>
        <IconLink
          v-if="item.permalink"
          :url="item.permalink"
          class="-mr-1.5 -mb-0.5 shrink-0"
        />
      </div>
    </div>
  </RuiCard>
</template>
