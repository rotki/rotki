<script setup lang="ts">
import { type BigNumber, Zero } from '@rotki/common';
import { RuiAlert, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import { buildCostBasisEventsRoute } from '@/modules/history/pnl/components/pnl-breakdown-helpers';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import { type PnlAppliedRule, PnlRuleScope, type PnlSummaryFilter } from '@/modules/history/pnl/types';

/**
 * Says how much of the report comes from plain receives and sends.
 *
 * @remarks
 * The default rules tax an event that only says something arrived or left. A transfer to an
 * account rotki does not track looks exactly like that, so it inflates the income and the losses.
 * One line when those events barely move the total, opened up when they could change it.
 */
const { appliedRules, disabled = false, filter, profitCurrency, totalPnl } = defineProps<{
  appliedRules: PnlAppliedRule[];
  disabled?: boolean;
  filter?: PnlSummaryFilter;
  profitCurrency: string;
  totalPnl: BigNumber;
}>();

interface PlainEvents {
  count: number;
  impact: BigNumber;
}

/** The part of the total these events have to reach before the note opens by itself. */
const SIGNIFICANT_SHARE = 0.1;

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const detailsId = useId();
const userOpen = ref<boolean>();

function plainEventsOf(eventType: string): PlainEvents | undefined {
  const rule = appliedRules.find(item => item.scope === PnlRuleScope.DEFAULT
    && item.taxable
    && item.eventType === eventType
    && item.eventSubtype === 'none'
    && item.matchedEvents > 0);
  return rule && { count: rule.matchedEvents, impact: rule.pnlImpact };
}

const receives = computed<PlainEvents | undefined>(() => plainEventsOf('receive'));
const spends = computed<PlainEvents | undefined>(() => plainEventsOf('spend'));
const reviewTypes = computed<string[]>(() => [
  ...(get(receives) ? ['receive'] : []),
  ...(get(spends) ? ['spend'] : []),
]);

const significant = computed<boolean>(() => {
  const moved = (get(receives)?.impact.abs() ?? Zero).plus(get(spends)?.impact.abs() ?? Zero);
  return moved.gt(0) && moved.gte(totalPnl.abs().multipliedBy(SIGNIFICANT_SHARE));
});

const open = computed<boolean>(() => get(userOpen) ?? get(significant));

function toggle(): void {
  set(userOpen, !get(open));
}

watch(() => [filter?.fromTimestamp, filter?.toTimestamp], () => {
  set(userOpen, undefined);
});
</script>

<template>
  <RuiAlert
    v-if="reviewTypes.length > 0"
    type="info"
    data-testid="pnl-transfers-note"
  >
    <div class="flex flex-col gap-1.5 text-sm">
      <button
        type="button"
        class="flex flex-wrap items-center gap-x-4 gap-y-0.5 min-h-6 pr-6 relative text-left cursor-pointer rounded-sm focus-visible:focus-ring"
        :aria-expanded="open"
        :aria-controls="detailsId"
        data-testid="pnl-transfers-toggle"
        @click="toggle()"
      >
        <span class="font-medium sm:grow">{{ t('history.pnl.transfers.title') }}</span>
        <span
          v-if="receives"
          class="inline-flex flex-wrap items-center gap-x-1"
          data-testid="pnl-transfers-receives"
        >
          {{ t('history.pnl.transfers.receives', { count: formatCount(receives.count) }, receives.count) }}
          <FiatDisplay
            :value="receives.impact"
            :currency="profitCurrency"
            pnl
            no-tooltip
          />
        </span>
        <span
          v-if="spends"
          class="inline-flex flex-wrap items-center gap-x-1"
          data-testid="pnl-transfers-spends"
        >
          {{ t('history.pnl.transfers.spends', { count: formatCount(spends.count) }, spends.count) }}
          <FiatDisplay
            :value="spends.impact"
            :currency="profitCurrency"
            pnl
            no-tooltip
          />
        </span>
        <RuiIcon
          name="lu-chevron-down"
          size="18"
          class="absolute right-0 top-px transition-transform"
          :class="{ '-rotate-90': !open }"
        />
      </button>
      <div
        v-if="open"
        :id="detailsId"
        class="flex flex-col gap-1.5"
        data-testid="pnl-transfers-details"
      >
        <span>{{ t('history.pnl.transfers.description') }}</span>
        <div class="flex flex-wrap gap-x-4">
          <PnlActionLink
            :to="buildCostBasisEventsRoute({ ...filter, eventSubtype: 'none', eventTypes: reviewTypes })"
            :disabled="disabled"
            size="sm"
            data-testid="pnl-transfers-events-link"
          >
            {{ t('history.pnl.transfers.review_events') }}
          </PnlActionLink>
          <PnlActionLink
            :to="{ name: '/settings/accounting/' }"
            :disabled="disabled"
            size="sm"
            data-testid="pnl-transfers-rules-link"
          >
            {{ t('history.pnl.health.review_accounting_rules') }}
          </PnlActionLink>
        </div>
      </div>
    </div>
  </RuiAlert>
</template>
