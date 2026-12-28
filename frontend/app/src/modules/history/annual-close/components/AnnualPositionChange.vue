<script setup lang="ts">
import type { AnnualComparison } from '../types';
import { type BigNumber, bigNumberify } from '@rotki/common';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { sharedDecimals } from '@/modules/assets/amount-display/amount-comparison';
import AmountDiffDisplay from '@/modules/assets/amount-display/components/AmountDiffDisplay.vue';
import { utcDateTime } from '../annual-form';

const { before = false, position } = defineProps<{
  before?: boolean;
  position: Partial<NonNullable<AnnualComparison['positions']>[number]>;
}>();

interface ComparedAmount {
  amount: BigNumber;
  reference: BigNumber;
  decimals: number;
}

const { t } = useI18n({ useScope: 'global' });
const quantity = computed<ComparedAmount | undefined>(() => before
  ? compare(position.beforeAmount, position.afterAmount)
  : compare(position.afterAmount, position.beforeAmount));
const arrival = computed<number | undefined>(() => before ? position.beforeArrivalTimestamp : position.afterArrivalTimestamp);
const receiptAsset = computed<string | undefined>(() => before ? position.beforeReceiptAsset : position.afterReceiptAsset);
const receipt = computed<ComparedAmount | undefined>(() => {
  const sameToken = position.beforeReceiptAsset === position.afterReceiptAsset;
  return before
    ? compare(position.beforeReceiptAmount, sameToken ? position.afterReceiptAmount : undefined)
    : compare(position.afterReceiptAmount, sameToken ? position.beforeReceiptAmount : undefined);
});

function compare(value?: string, other?: string): ComparedAmount | undefined {
  if (!value)
    return undefined;
  const amount = bigNumberify(value);
  const reference = other ? bigNumberify(other) : amount;
  return { amount, decimals: sharedDecimals(amount, reference), reference };
}
</script>

<template>
  <div
    class="ms-auto max-w-60 whitespace-normal wrap-anywhere"
    :data-testid="before ? 'annual-position-before' : 'annual-position-after'"
  >
    <AmountDiffDisplay
      v-if="quantity"
      v-bind="quantity"
      no-exponential
    />
    <span v-else>{{ t('history.annual_close.no_position') }}</span>
    <div v-if="arrival !== undefined">
      {{ t('history.annual_close.arrival', { time: utcDateTime(arrival) }) }}
    </div>
    <div
      v-if="receiptAsset"
      class="text-caption text-rui-text-secondary"
    >
      {{ t('history.annual_close.receipt_token', { asset: receiptAsset }) }}
      <AmountDiffDisplay
        v-if="receipt"
        v-bind="receipt"
        no-exponential
      />
    </div>
  </div>
</template>
