<script setup lang="ts">
import type { AssetBalanceWithPrice } from '@rotki/common';
import type { AssetSpamMark } from '@/modules/assets/spam/use-asset-spam-estimate';
import type { AssetDisplay } from '@/modules/assets/types';
import { computed } from 'vue';
import ManualBalanceMissingAssetWarning from '@/modules/accounts/manual-balances/ManualBalanceMissingAssetWarning.vue';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';

const { spam } = defineProps<{
  asset: AssetBalanceWithPrice;
  isAssetMissing: boolean;
  /** The spam ring and label, worked out by the table so the whole list is scored in one request. */
  spam?: AssetSpamMark;
}>();

const emit = defineEmits<{
  'missing-asset-click': [item: AssetBalanceWithPrice];
}>();

/** The dashboard rows are compact: a 28px icon in the small avatar box. */
const DISPLAY: AssetDisplay = { dense: true, size: '28px' };

const display = computed<AssetDisplay>(() => (spam ? { ...DISPLAY, ring: spam.ring } : DISPLAY));

function onMissingAssetClick(item: AssetBalanceWithPrice): void {
  emit('missing-asset-click', item);
}
</script>

<template>
  <ManualBalanceMissingAssetWarning
    v-if="isAssetMissing"
    @click="onMissingAssetClick(asset)"
  />

  <div
    v-else
    class="[&_.text-caption]:leading-4!"
  >
    <AssetDetails
      :asset="asset.asset"
      :display="display"
      :resolution="{ isCollectionParent: !!asset.breakdown }"
    >
      <template
        v-if="spam"
        #title-suffix
      >
        <SpamLabel
          :assessment="spam.assessment"
          :marked="spam.marked"
        />
      </template>
    </AssetDetails>
  </div>
</template>
