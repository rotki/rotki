<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import type { SpamAssessment } from '@/modules/assets/spam/use-spam-assessments';
import type { DataIssue } from '@/modules/history/data-issues/schemas';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import ValueDisplay from '@/modules/assets/amount-display/components/ValueDisplay.vue';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import SpamLabel from '@/modules/assets/spam/SpamLabel.vue';
import { useSpamMarker } from '@/modules/assets/spam/use-spam-marker';
import { describeMissingPrice } from '@/modules/history/data-issues/pnl-transforms';

const { assessment, asset, priceIssue } = defineProps<{
  asset: string;
  assessment?: SpamAssessment;
  priceIssue?: DataIssue;
}>();

const { t } = useI18n({ useScope: 'global' });
const { spamMarker } = useSpamMarker();
const marker = computed<ReturnType<typeof spamMarker>>(() => spamMarker(asset, assessment));
const amount = computed<BigNumber | undefined>(() => priceIssue && describeMissingPrice(priceIssue)?.amounts.amount);
</script>

<template>
  <div class="flex flex-col items-start gap-1 min-w-0">
    <div class="flex items-center gap-1 min-w-0 max-w-full">
      <span
        v-if="priceIssue?.priceAsset"
        class="text-caption text-rui-text-secondary"
      >
        {{ t('data_issues.price_impact.grouped_as') }}
      </span>
      <AssetDetails
        class="min-w-0 max-w-full"
        :asset="asset"
        :display="{ dense: !!priceIssue, ring: marker?.ring }"
      >
        <template
          v-if="marker"
          #subtitle
        >
          <SpamLabel
            :assessment="assessment"
            :marked="marker.marked"
          />
        </template>
      </AssetDetails>
    </div>
    <div
      v-if="amount"
      class="flex items-center gap-1 text-caption tabular-nums"
    >
      <ValueDisplay
        :value="amount"
        data-testid="data-issue-price-amount"
      />
      <AssetDetails
        v-if="priceIssue?.priceAsset"
        :asset="priceIssue.priceAsset"
        :display="{ dense: true, inline: true, size: '16px' }"
      />
    </div>
  </div>
</template>
