<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import { RuiSkeletonLoader, RuiTooltip } from '@rotki/ui-library';
import { createReusableTemplate } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { computed, type StyleValue } from 'vue';
import { useI18n } from 'vue-i18n';
import { ValueDisplay } from '@/modules/assets/amount-display/components';
import { useAssetInfoCache } from '@/modules/assets/use-asset-info-cache';
import { useAssetInfoRetrieval } from '@/modules/assets/use-asset-info-retrieval';
import { useNftDomainWhitelist } from '@/modules/balances/nft/use-nft-domain-whitelist';
import { useNftImage } from '@/modules/balances/nft/use-nft-image';
import AppImage from '@/modules/shell/components/AppImage.vue';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';
import HashLink from '@/modules/shell/components/HashLink.vue';

const { amount, identifier, size = '50px', styled } = defineProps<{
  identifier: string;
  /** The units held, shown next to the name when there is more than one. */
  amount?: BigNumber;
  styled?: StyleValue;
  size?: string;
}>();

const { useAssetInfo } = useAssetInfoRetrieval();

const balanceData = useAssetInfo(() => identifier);

const { t } = useI18n({ useScope: 'global' });

const imageUrlSource = computed<string | null>(() => get(balanceData)?.imageUrl || null);

const { isVideo, onMediaError, renderedMedia, shouldRender } = useNftImage(imageUrlSource);
const { allowDomain, domain, question } = useNftDomainWhitelist(imageUrlSource);

/** The media, which opens the question to allow its domain only while that domain hides it. */
const [DefineMedia, ReuseMedia] = createReusableTemplate<{ attrs: Record<string, unknown> }>();

const TIMES = '×';

/** The number of units, which follows the name or the token id. */
const [DefineUnits, ReuseUnits] = createReusableTemplate();

const collectionName = computed<string | null>(() => {
  const data = get(balanceData);
  if (!data || !data.collectionName)
    return null;

  const tokenId = identifier.split('_')[3];
  return `${data.collectionName} #${tokenId}`;
});

const name = computed<string | null>(() => {
  const data = get(balanceData);
  return data?.name || get(collectionName);
});

const { isPending } = useAssetInfoCache();
const isNftDetailLoading = isPending(() => identifier);

const units = computed<BigNumber | undefined>(() => (amount?.gt(1) ? amount : undefined));

const fallbackData = computed(() => {
  const data = identifier.split('_');
  return {
    address: data[2],
    tokenId: data[3],
  };
});
</script>

<template>
  <div>
    <DefineUnits>
      <span
        v-if="units"
        class="flex shrink-0 gap-1 text-rui-text-secondary"
        data-testid="nft-details-units"
      >
        {{ TIMES }}
        <ValueDisplay
          :value="units"
          :format="{ integer: true }"
        />
      </span>
    </DefineUnits>
    <DefineMedia #default="{ attrs }">
      <RuiTooltip
        :options="{ placement: 'top' }"
        :disabled="shouldRender"
        :open-delay="400"
        class="shrink-0"
        :class-names="{ tooltip: 'max-w-40' }"
      >
        <template #activator>
          <div
            class="my-2 bg-rui-grey-200 rounded-sm flex items-center justify-center"
            :style="[styled, { width: size, height: size, maxWidth: size, minWidth: size }]"
            data-testid="nft-details-media"
            v-bind="attrs"
          >
            <video
              v-if="isVideo"
              width="100%"
              height="100%"
              :src="renderedMedia"
              @error="onMediaError()"
            />
            <AppImage
              v-else
              class="rounded-sm overflow-hidden"
              :src="renderedMedia"
              :size="size"
              fit="contain"
              @error="onMediaError()"
            />
          </div>
        </template>

        {{ t('nft_balance_table.hidden_hint') }}
        {{ t('nft_gallery.allow_domain') }}
        <strong class="text-rui-warning-lighter">
          {{ domain }}
        </strong>
      </RuiTooltip>
    </DefineMedia>
    <div class="flex items-center overflow-hidden">
      <ReuseMedia
        v-if="shouldRender"
        :attrs="{}"
      />
      <ConfirmPopover
        v-else
        class="cursor-pointer"
        :question="question"
        @confirm="allowDomain()"
      >
        <template #activator="{ attrs }">
          <ReuseMedia :attrs="attrs" />
        </template>
      </ConfirmPopover>

      <div class="ml-3 overflow-hidden flex-1 min-w-0">
        <template v-if="isNftDetailLoading">
          <RuiSkeletonLoader class="mt-1 mb-1.5 w-30" />
          <RuiSkeletonLoader class="mt-1 w-20" />
        </template>
        <div
          v-else-if="name"
          class="flex-1 max-w-100"
        >
          <div class="flex items-center gap-1 font-medium">
            <span class="text-truncate">{{ name }}</span>
            <ReuseUnits />
          </div>
          <div
            v-if="collectionName"
            class="text-rui-text-secondary text-caption text-truncate"
          >
            {{ collectionName }}
          </div>
        </div>
        <div v-else>
          <div class="flex items-center gap-1 font-medium">
            <span class="text-truncate">{{ t('nft_balance_table.token_id') }} {{ fallbackData.tokenId }}</span>
            <ReuseUnits />
          </div>
          <div class="text-caption text-rui-text-secondary">
            <HashLink
              :text="fallbackData.address"
              location="eth"
            />
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
