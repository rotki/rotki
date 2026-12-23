<script setup lang="ts">
import type { BigNumber } from '@rotki/common';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay } from '@/modules/assets/amount-display/components';

const { amount, asset, signed = false } = defineProps<{
  amount: BigNumber | null;
  asset?: string;
  /** Show a leading `+` for a positive value, as for a balance difference. */
  signed?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <span
    v-if="amount === null"
    class="text-rui-text-secondary"
    :title="t('data_issues.reconciliation.not_available')"
    data-testid="reconciliation-amount-unavailable"
  >
    {{ t('data_issues.reconciliation.no_value') }}
  </span>
  <AssetAmountDisplay
    v-else
    class="tabular-nums"
    :amount="amount"
    :asset="asset"
    :signed="signed"
  />
</template>
