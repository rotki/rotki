<script setup lang="ts">
import type { Adjustment, AnnualDetail } from '../types';
import { bigNumberify } from '@rotki/common';
import { RuiAlert, RuiButton, RuiChip, RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { formatUtcDate } from '@/modules/history/pnl/pnl-period';
import ConfirmPopover from '@/modules/shell/components/ConfirmPopover.vue';
import { type RevisionConflict, utcDateTime } from '../annual-form';
import AnnualComparison from './AnnualComparison.vue';
import AnnualIncludedRecords from './AnnualIncludedRecords.vue';
import AnnualReviewTable from './AnnualReviewTable.vue';
import AnnualRevisionWarning from './AnnualRevisionWarning.vue';

const { busy, conflict, detail } = defineProps<{
  busy?: 'approve' | 'delete' | 'download' | 'load';
  conflict?: RevisionConflict;
  detail: AnnualDetail;
}>();

const emit = defineEmits<{
  'approve': [identifier: number];
  'adjust': [adjustment?: Adjustment];
  'delete-draft': [identifier: number];
  'download': [];
  'rollover': [];
}>();

const { t, locale } = useI18n({ useScope: 'global' });

const blocking = computed<number>(() => detail.report.issues.filter(issue => issue.blocking).length);
const metrics = computed<{ label: string; value: string; pnl?: boolean }[]>(() => [
  { label: t('history.annual_close.event_pnl'), pnl: true, value: detail.report.eventPnl },
  { label: t('history.annual_close.loss'), value: detail.report.loss },
  { label: t('history.annual_close.reversal'), value: detail.report.reversal },
  { label: t('history.pnl.breakdown.columns.total_pnl'), pnl: true, value: detail.report.totalPnl },
]);

const valuation = computed<string>(() => {
  if (detail.policy === 'cost')
    return t('history.annual_close.cost');
  const policy = detail.policy === 'annual_reset' ? t('history.annual_close.annual_reset') : t('history.annual_close.lower_of_cost');
  return t('history.annual_close.valuation', { policy, threshold: detail.inputs.threshold ?? '0.05' });
});

const opening = computed<string>(() => {
  if (detail.parentId !== null && detail.inputs.openingChangeReason)
    return t('history.annual_close.adjusted_revision', { year: detail.year - 1, identifier: detail.parentId });
  if (detail.parentId !== null)
    return t('history.annual_close.revision', { year: detail.year - 1, identifier: detail.parentId });
  return detail.inputs.positionsCsv?.trim() ? t('history.annual_close.csv') : t('history.annual_close.zero');
});
</script>

<template>
  <section
    class="flex flex-col gap-4"
    data-testid="annual-review"
  >
    <div class="flex flex-col gap-4 rounded-rui-card border border-default bg-rui-surface p-4">
      <div class="flex flex-col items-start gap-3 xl:flex-row xl:flex-wrap xl:items-center xl:justify-between">
        <div class="flex flex-wrap items-center gap-2">
          <h2 class="text-h6">
            {{ t('history.annual_close.revision', { year: detail.year, identifier: detail.identifier }) }}
          </h2>
          <RuiChip
            :color="detail.approved ? 'success' : 'info'"
            variant="tonal"
            size="sm"
            data-testid="annual-status"
          >
            {{ detail.approved ? t('history.annual_close.approved') : t('history.annual_close.draft') }}
          </RuiChip>
        </div>
        <div class="flex max-w-80 flex-wrap items-center gap-2 xl:max-w-full">
          <ConfirmPopover
            v-if="!detail.approved"
            :question="{
              title: t('history.annual_close.approve_title', { year: detail.year, identifier: detail.identifier }),
              message: t('history.annual_close.approve_hint'),
              confirmLabel: t('history.annual_close.approve'),
            }"
            @confirm="emit('approve', detail.identifier)"
          >
            <template #activator="{ attrs }">
              <RuiButton
                v-bind="attrs"
                color="primary"
                :disabled="!!busy || blocking > 0 || !!conflict"
                :loading="busy === 'approve'"
                data-testid="annual-approve"
              >
                {{ t('history.annual_close.approve') }}
              </RuiButton>
            </template>
          </ConfirmPopover>
          <RuiButton
            v-else-if="detail.year < 2099 && !conflict"
            color="primary"
            :disabled="!!busy"
            data-testid="annual-rollover"
            @click="emit('rollover')"
          >
            {{ t('history.annual_close.rollover', { year: detail.year + 1 }) }}
          </RuiButton>
          <RuiButton
            color="primary"
            variant="outlined"
            :disabled="!!busy"
            data-testid="annual-adjust"
            @click="emit('adjust')"
          >
            {{ t('history.annual_close.adjust') }}
          </RuiButton>
          <ConfirmPopover
            v-if="!detail.approved"
            :question="{
              message: t('history.annual_close.delete_hint', { year: detail.year, identifier: detail.identifier }),
              confirmLabel: t('history.annual_close.delete_draft'),
              tone: 'error',
            }"
            @confirm="emit('delete-draft', detail.identifier)"
          >
            <template #activator="{ attrs }">
              <RuiButton
                v-bind="attrs"
                color="error"
                variant="text"
                :disabled="!!busy"
                :loading="busy === 'delete'"
                data-testid="annual-delete-draft"
              >
                {{ t('history.annual_close.delete_draft') }}
              </RuiButton>
            </template>
          </ConfirmPopover>
          <RuiButton
            variant="outlined"
            :disabled="!!busy"
            :loading="busy === 'download'"
            data-testid="annual-download"
            @click="emit('download')"
          >
            <template #prepend>
              <RuiIcon name="lu-file-down" />
            </template>
            {{ t('history.annual_close.download') }}
          </RuiButton>
        </div>
      </div>
      <div class="flex flex-wrap gap-x-4 gap-y-1 text-body-2 text-rui-text-secondary">
        <span>
          {{ t('history.annual_close.frozen', {
            date: formatUtcDate(new Date(detail.createdAt * 1000), locale),
            time: utcDateTime(detail.createdAt).slice(11),
          }) }}
        </span>
        <span>{{ t('history.annual_close.opened_with', { opening }) }}</span>
        <span>{{ detail.inputs.samePoolSwap === 'market' ? t('history.annual_close.swap_market') : t('history.annual_close.swap_carry') }}</span>
        <span v-if="detail.inputs.poolCustody">{{ t('history.annual_close.pool_custody_summary') }}</span>
        <span data-testid="annual-valuation">{{ valuation }}</span>
      </div>
      <dl class="grid grid-cols-2 gap-4 border-t border-default pt-4 xl:grid-cols-4">
        <div
          v-for="metric in metrics"
          :key="metric.label"
          class="flex min-w-0 flex-col gap-1"
        >
          <dt class="text-body-2 text-rui-text-secondary">
            {{ metric.label }}
          </dt>
          <dd class="text-h6 tabular-nums wrap-anywhere">
            <FiatDisplay
              :value="bigNumberify(metric.value)"
              :pnl="metric.pnl"
              currency="EUR"
            />
          </dd>
        </div>
      </dl>
      <section
        v-if="detail.report.openingChanges || detail.inputs.openingChangeReason"
        class="flex min-w-0 flex-col gap-2 border-t border-default pt-3"
        data-testid="annual-opening-changes"
      >
        <h3 class="text-subtitle-1 font-medium">
          {{ t('history.annual_close.opening_reconciliation') }}
        </h3>
        <p
          v-if="detail.inputs.openingChangeReason"
          class="text-body-2 whitespace-pre-wrap wrap-anywhere"
          data-testid="annual-opening-reason"
        >
          <span class="block font-medium">{{ t('history.annual_close.opening_reason') }}</span>
          {{ detail.inputs.openingChangeReason }}
        </p>
        <AnnualComparison
          v-if="detail.report.openingChanges"
          :comparison="detail.report.openingChanges"
        />
      </section>
      <AnnualComparison
        v-if="detail.report.comparison"
        :comparison="detail.report.comparison"
      />
      <AnnualIncludedRecords
        :payments="detail.inputs.payments"
        :kusama="detail.inputs.kusama"
      />
      <p
        v-if="detail.inputs.pricesCsv || detail.inputs.overridesCsv || detail.inputs.adjustmentsCsv"
        class="text-body-2 text-rui-text-secondary"
      >
        {{ t('history.annual_close.revise_csv') }}
      </p>
      <p
        v-if="detail.inputs.notes"
        class="whitespace-pre-wrap wrap-anywhere text-body-2"
      >
        {{ detail.inputs.notes }}
      </p>
    </div>
    <AnnualRevisionWarning
      v-if="conflict"
      :conflict="conflict"
      :year="detail.year"
    />
    <RuiAlert
      v-if="blocking > 0"
      type="warning"
      data-testid="annual-blocking"
    >
      {{ t('history.annual_close.blocked', { count: blocking }, blocking) }}
    </RuiAlert>
    <AnnualReviewTable
      :detail="detail"
      :disabled="!!busy"
      @adjust="emit('adjust', $event)"
    />
  </section>
</template>
