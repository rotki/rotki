<script setup lang="ts">
import { type BigNumber, bigNumberify, Zero } from '@rotki/common';
import { RuiAlert, RuiButton } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { kusamaKey, type KusamaPreview, type KusamaRecord } from '../annual-imports';
import { type KusamaReview, reviewKusama } from '../kusama-review';
import { useKusamaLabels } from '../use-kusama-labels';
import AnnualImportConfirm from './AnnualImportConfirm.vue';
import AnnualRecordsTable from './AnnualRecordsTable.vue';

const { included, preview } = defineProps<{
  included: KusamaRecord[];
  preview: KusamaPreview;
}>();

const emit = defineEmits<{
  apply: [records: KusamaRecord[]];
  clear: [];
  remove: [key: string];
}>();

interface Activity {
  count: number;
  amount: BigNumber;
}

const { t } = useI18n({ useScope: 'global' });
const kinds = useKusamaLabels();
const selection = shallowRef<Set<string>>(new Set());
const records = computed<Map<string, KusamaRecord>>(() => new Map(preview.kusama.map(row => [kusamaKey(row), row])));
const senders = computed<Map<string, string>>(() => new Map(preview.senders?.map(row => [row.reference, row.address])));
const rows = computed<KusamaRecord[]>(() => [...get(records).values()]);
const review = computed<KusamaReview>(() => reviewKusama(get(records), included));
const selected = computed<KusamaRecord[]>(() => get(rows).filter(row => get(selection).has(kusamaKey(row))));
const totals = computed<Map<KusamaRecord['kind'], Activity>>(() => {
  const grouped = new Map<KusamaRecord['kind'], Activity>();
  for (const { kind, amount } of get(rows)) {
    const previous = grouped.get(kind) ?? { amount: Zero, count: 0 };
    grouped.set(kind, { amount: previous.amount.plus(bigNumberify(amount)), count: previous.count + 1 });
  }
  return grouped;
});

function toggle(key: string): void {
  if (!get(review).selectable.has(key))
    return;
  const next = new Set(get(selection));
  if (next.has(key))
    next.delete(key);
  else
    next.add(key);
  set(selection, next);
}

watch(review, () => set(selection, new Set<string>()));
</script>

<template>
  <div class="flex min-w-0 flex-col gap-3">
    <RuiAlert
      v-if="rows.some(row => row.kind === 'fee' || row.kind === 'grant')"
      type="warning"
    >
      {{ t('history.annual_close.external.verify_signer') }}
    </RuiAlert>
    <dl
      class="flex flex-wrap gap-x-6 gap-y-2"
      data-testid="annual-kusama-totals"
    >
      <div
        v-for="[kind, total] in totals"
        :key="kind"
      >
        <dt class="text-body-2 text-rui-text-secondary">
          {{ kinds[kind] }} ({{ total.count }})
        </dt>
        <dd class="font-medium tabular-nums wrap-anywhere">
          {{ t('history.annual_close.external.ksm_amount', { amount: total.amount.toFixed() }) }}
        </dd>
      </div>
    </dl>
    <p
      class="text-body-2 text-rui-text-secondary"
      data-testid="annual-kusama-counts"
    >
      {{ t('history.annual_close.external.kusama_counts', {
        count: rows.length,
        skipped: preview.skipped,
        unclaimed: preview.unclaimed,
        duplicates: preview.duplicates + preview.kusama.length - rows.length,
        included: review.locked.size,
      }) }}
    </p>
    <RuiAlert
      v-if="review.conflicts.size > 0"
      type="warning"
      data-testid="annual-import-conflict"
    >
      {{ t('history.annual_close.external.conflict_hint', { count: review.conflicts.size }) }}
    </RuiAlert>
    <RuiAlert
      v-if="totals.has('receipt')"
      type="warning"
      data-testid="annual-receipt-warning"
    >
      {{ t('history.annual_close.external.review_receipts') }}
    </RuiAlert>
    <AnnualRecordsTable
      :records="rows"
      :senders="senders"
      :selected="selection"
      :locked="review.locked"
      :conflicts="review.conflicts"
      @remove="emit('remove', $event)"
      @toggle="toggle($event)"
    >
      <div class="flex flex-wrap items-center gap-2">
        <RuiButton
          color="primary"
          variant="outlined"
          size="sm"
          :disabled="review.selectable.size === 0"
          data-testid="annual-select-kusama"
          @click="selection = new Set(review.selectable)"
        >
          {{ t('history.annual_close.external.select_all', { count: review.selectable.size }) }}
        </RuiButton>
        <RuiButton
          variant="text"
          size="sm"
          :disabled="selection.size === 0"
          data-testid="annual-deselect-kusama"
          @click="selection = new Set()"
        >
          {{ t('history.annual_close.external.deselect') }}
        </RuiButton>
      </div>
    </AnnualRecordsTable>
    <AnnualImportConfirm
      :records="selected"
      :label="t('history.annual_close.external.reviewed')"
      @apply="emit('apply', selected)"
      @clear="emit('clear')"
    />
  </div>
</template>
