<script setup lang="ts">
import type { NftCollectionTotals } from '@/modules/balances/nft/use-nft-collections';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import PlanLimitMessage from '@/modules/premium/PlanLimitMessage.vue';

defineProps<{
  totals: NftCollectionTotals;
}>();

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();
</script>

<template>
  <div
    class="flex flex-col gap-1"
    data-testid="nft-gallery-summary"
  >
    <!-- Its two lines match the ones of NftCollectionHeader, so that opening a collection moves nothing below. -->
    <div class="flex min-h-10 items-center">
      <FiatDisplay
        class="text-h4 font-bold"
        :value="totals.value"
      />
    </div>
    <div class="flex min-h-6 flex-wrap items-center gap-x-3 gap-y-1 text-body-2 text-rui-text-secondary">
      <span>
        {{ t('nft_gallery.summary.nfts', { count: formatCount(totals.nfts) }, totals.nfts) }}
        {{ t('nft_gallery.summary.collections', { count: formatCount(totals.collections) }, totals.collections) }}
      </span>
      <PlanLimitMessage
        v-if="totals.shown < totals.nfts"
        :label="t('plan_limit.labels.nfts')"
        :limit="totals.shown"
        :total="totals.nfts"
        data-testid="nft-gallery-plan-limit"
      />
    </div>
  </div>
</template>
