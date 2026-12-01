<script setup lang="ts">
import type { AssetWithResolutionStatus } from '@/modules/assets/use-asset-info-retrieval';
import type { AssetIconRing } from '@/modules/shell/components/asset-icon-display';
import { RuiButton } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetExternalLinks from '@/modules/assets/AssetExternalLinks.vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import { useAssetSpamEstimate } from '@/modules/assets/spam/use-asset-spam-estimate';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import AssetIcon from '@/modules/shell/components/AssetIcon.vue';
import HashLink from '@/modules/shell/components/HashLink.vue';

interface HeadingContract {
  address: string;
  location?: string;
}

const { asset, contractInfo, identifier, isCollectionParent, isCustomAsset, spamLoading = false } = defineProps<{
  identifier: string;
  asset: AssetWithResolutionStatus | null | undefined;
  contractInfo: HeadingContract | undefined;
  isCustomAsset: boolean | undefined;
  isCollectionParent: boolean;
  /** Disables the spam toggle in the label's popover while a change is saving. */
  spamLoading?: boolean;
}>();

const emit = defineEmits<{
  'toggle-spam': [];
}>();

const { t } = useI18n({ useScope: 'global' });

/** Marked spam is decided; otherwise the model is asked once, since the user opened this asset on purpose. */
const spamMarked = computed<boolean>(() => asset?.isSpam ?? false);
const { assessment: spamAssessment } = useAssetSpamEstimate(
  () => (isCollectionParent || isCustomAsset ? '' : identifier),
  { isSpam: spamMarked },
);

/** Marked spam rings red, a flagged estimate rings amber, anything else shows nothing. */
const spamRing = computed<AssetIconRing | undefined>(() => {
  if (get(spamMarked))
    return 'error';
  const current = get(spamAssessment);
  return current?.status === 'ready' && current.prediction.flagged ? 'warning' : undefined;
});

const { getChainName } = useSupportedChains();

const title = computed<string | undefined>(() => (isCustomAsset ? asset?.name : asset?.symbol) ?? undefined);

const subtitle = computed<string | undefined>(() => (isCustomAsset ? asset?.customAssetType : asset?.name) ?? undefined);

const chainName = computed<string | undefined>(() => {
  const location = contractInfo?.location;
  return location ? getChainName(location) : undefined;
});
</script>

<template>
  <div class="flex items-center gap-4 min-w-0">
    <AssetIcon
      :identifier="identifier"
      size="48px"
      :show-chain="!isCollectionParent"
      :ring="spamRing"
    />

    <div class="flex flex-col min-w-0">
      <div class="flex items-baseline gap-2 min-w-0">
        <span class="text-h5 leading-7 font-semibold truncate">{{ title }}</span>
        <SpamLabel
          v-if="spamRing"
          :assessment="spamAssessment"
          :marked="spamMarked"
        >
          <template #actions>
            <div>
              <RuiButton
                :color="spamMarked ? 'secondary' : 'warning'"
                variant="outlined"
                size="sm"
                :loading="spamLoading"
                data-testid="asset-spam-toggle"
                @click="emit('toggle-spam')"
              >
                {{ spamMarked ? t('assets.action.unmark_as_spam') : t('assets.action.mark_as_spam') }}
              </RuiButton>
            </div>
          </template>
        </SpamLabel>
      </div>
      <div
        class="flex flex-wrap items-center gap-x-2 h-6 text-sm text-rui-text-secondary"
        data-testid="asset-meta"
      >
        <span v-if="subtitle">{{ subtitle }}</span>
        <template v-if="contractInfo">
          <span
            v-if="subtitle"
            class="size-1 rounded-full bg-rui-text-disabled"
          />
          <span v-if="chainName">{{ chainName }}</span>
          <HashLink
            :location="contractInfo.location"
            type="token"
            :text="contractInfo.address"
            :display-mode="contractInfo.location ? 'default' : 'copy'"
            size="14"
          />
        </template>
        <template v-if="asset?.coingecko || asset?.cryptocompare">
          <span class="size-1 rounded-full bg-rui-text-disabled" />
          <AssetExternalLinks
            :coingecko="asset.coingecko"
            :cryptocompare="asset.cryptocompare"
          />
        </template>
      </div>
    </div>
  </div>
</template>
