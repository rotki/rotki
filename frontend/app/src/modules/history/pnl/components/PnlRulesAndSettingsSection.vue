<script setup lang="ts">
import {
  type DataTableColumn,
  type DataTableSortData,
  RuiChip,
  RuiDataTable,
  RuiIcon,
  RuiTab,
  RuiTabs,
  type TablePaginationData,
} from '@rotki/ui-library';
import { createReusableTemplate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import { onePage } from '@/modules/core/table/pagination-filter-utils';
import TableFrame from '@/modules/core/table/TableFrame.vue';
import PnlActionLink from '@/modules/history/pnl/components/PnlActionLink.vue';
import { type PnlAppliedRule, type PnlCostBasisSettings, PnlRuleScope } from '@/modules/history/pnl/types';
import AccountingSettingsDisplay, { type DisplayableAccountingSettings } from '@/modules/reports/AccountingSettingsDisplay.vue';
import AccountingRuleEventCell from '@/modules/settings/accounting/rule/AccountingRuleEventCell.vue';
import AccountingTreatmentChip from '@/modules/settings/accounting/rule/AccountingTreatmentChip.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';

const {
  appliedRules,
  canReviewUnruled = false,
  disabled = false,
  hasRealizedEvents = true,
  periodKey,
  rulesAttributionComplete,
  settings,
  unruledEventsCount,
} = defineProps<{
  settings: PnlCostBasisSettings;
  appliedRules: PnlAppliedRule[];
  canReviewUnruled?: boolean;
  disabled?: boolean;
  hasRealizedEvents?: boolean;
  periodKey: string;
  rulesAttributionComplete: boolean;
  unruledEventsCount: number;
}>();

const emit = defineEmits<{
  'review-unruled': [];
}>();

const RulesFilter = {
  ALL: 'all',
  EVENT_OVERRIDES: 'event_overrides',
  TAXABLE: 'taxable',
} as const;

type RulesFilter = typeof RulesFilter[keyof typeof RulesFilter];

interface ScopeMeta {
  color: 'grey' | 'info' | 'warning';
  labelKey: MessageKey;
}

const SCOPE_META: Record<PnlRuleScope, ScopeMeta> = {
  [PnlRuleScope.DEFAULT]: {
    color: 'grey',
    labelKey: msg.$t('history.pnl.rules.scope.default'),
  },
  [PnlRuleScope.EVENT_OVERRIDE]: {
    color: 'warning',
    labelKey: msg.$t('history.pnl.rules.scope.event_override'),
  },
  [PnlRuleScope.PROTOCOL]: {
    color: 'info',
    labelKey: msg.$t('history.pnl.rules.scope.protocol'),
  },
};

const RULE_FILTER_TABS: readonly { labelKey: MessageKey; testId: string; value: RulesFilter }[] = [
  { labelKey: msg.$t('history.pnl.rules.filters.all'), testId: 'pnl-rules-filter-all', value: RulesFilter.ALL },
  { labelKey: msg.$t('history.pnl.rules.filters.taxable'), testId: 'pnl-rules-filter-taxable', value: RulesFilter.TAXABLE },
  { labelKey: msg.$t('history.pnl.rules.filters.event_overrides'), testId: 'pnl-rules-filter-overrides', value: RulesFilter.EVENT_OVERRIDES },
];

const RULES_AUTO_EXPAND_LIMIT = 15;

const { t } = useI18n({ useScope: 'global' });

const [DefineRuleCoverage, RuleCoverage] = createReusableTemplate();

const userExpanded = ref<boolean | null>(null);
const activeFilter = ref<RulesFilter>(RulesFilter.ALL);
const sort = ref<DataTableSortData<PnlAppliedRule>>({ column: undefined, direction: 'asc' });

const isRulesExpanded = computed<boolean>(() =>
  get(userExpanded) ?? appliedRules.length <= RULES_AUTO_EXPAND_LIMIT);

const displaySettings = computed<DisplayableAccountingSettings>(() => ({
  costBasisMethod: settings.costBasisMethod,
  ethStakingTaxableAfterWithdrawalEnabled: settings.ethStakingTaxableAfterWithdrawalEnabled,
  includeCrypto2crypto: settings.includeCrypto2crypto,
  includeFeesInCostBasis: settings.includeFeesInCostBasis,
  includeGasCosts: settings.includeGasCosts,
  negativeBalanceDustThreshold: settings.negativeBalanceDustThreshold,
  profitCurrency: settings.mainCurrency,
  taxfreeAfterPeriod: settings.taxfreeAfterPeriod,
  treatEth2AsEth: settings.treatEth2AsEth,
}));

const eventOverridesCount = computed<number>(() =>
  appliedRules.filter(rule => rule.scope === PnlRuleScope.EVENT_OVERRIDE).length);

const rulesSummary = computed<string>(() => t('history.pnl.rules.summary', {
  overrides: t('history.pnl.rules.summary_overrides', { count: get(eventOverridesCount) }, get(eventOverridesCount)),
  rules: t('history.pnl.rules.summary_rules', { count: appliedRules.length }, appliedRules.length),
}));

const filteredRules = computed<PnlAppliedRule[]>(() => {
  switch (get(activeFilter)) {
    case RulesFilter.TAXABLE:
      return appliedRules.filter(rule => rule.taxable);
    case RulesFilter.EVENT_OVERRIDES:
      return appliedRules.filter(rule => rule.scope === PnlRuleScope.EVENT_OVERRIDE);
    case RulesFilter.ALL:
    default:
      return appliedRules;
  }
});

const wholeTable = computed<TablePaginationData>(() => onePage(get(filteredRules).length));

const ruleCols = computed<DataTableColumn<PnlAppliedRule>[]>(() => [
  { class: 'whitespace-nowrap w-px', key: 'scope', label: t('history.pnl.rules.columns.scope') },
  { class: 'min-w-56', key: 'match', label: t('history.pnl.rules.columns.event_match') },
  { class: 'min-w-48', key: 'treatment', label: t('history.pnl.rules.columns.treatment') },
  { align: 'end', class: 'whitespace-nowrap', key: 'matchedEvents', label: t('history.pnl.rules.columns.matched_events'), sortable: true },
  { align: 'end', class: 'whitespace-nowrap', key: 'pnlImpact', label: t('history.pnl.rules.columns.pnl_impact'), sortable: true },
]);

function toggleRules(): void {
  set(userExpanded, !get(isRulesExpanded));
}

function overrideEventsLabel(rule: PnlAppliedRule): string | undefined {
  if (rule.scope !== PnlRuleScope.EVENT_OVERRIDE || !rule.eventIds || rule.eventIds.length === 0)
    return undefined;

  if (rule.eventIds.length === 1)
    return t('history.pnl.rules.event_id_single', { id: rule.eventIds[0] });

  return t('history.pnl.rules.event_ids_multiple', { count: rule.eventIds.length });
}

watch(
  () => periodKey,
  () => {
    set(userExpanded, null);
    set(activeFilter, RulesFilter.ALL);
    set(sort, { column: undefined, direction: 'asc' });
  },
);
</script>

<template>
  <div
    class="flex flex-col gap-6"
    data-testid="pnl-rules-and-settings-section"
  >
    <DefineRuleCoverage>
      <button
        v-if="canReviewUnruled && unruledEventsCount > 0"
        type="button"
        class="min-h-6 cursor-pointer text-xs font-medium text-rui-link hover:underline focus-visible:focus-ring"
        :disabled="disabled"
        data-testid="pnl-rules-review-unruled"
        @click="emit('review-unruled')"
      >
        {{ t('history.pnl.unruled.review_count', { count: unruledEventsCount }, unruledEventsCount) }}
      </button>
      <span
        v-else-if="unruledEventsCount > 0"
        class="text-xs text-rui-text-secondary"
        data-testid="pnl-rules-unruled-note"
      >
        {{ t('history.pnl.rules.unruled_note', { count: unruledEventsCount }, unruledEventsCount) }}
      </span>
      <span
        v-if="!rulesAttributionComplete"
        class="text-xs text-rui-text-secondary"
        data-testid="pnl-rules-incomplete-note"
      >
        {{ t('history.pnl.rules.attribution_incomplete_note') }}
      </span>
    </DefineRuleCoverage>

    <AccountingSettingsDisplay
      :accounting-settings="displaySettings"
      :subtitle="t('history.pnl.rules.settings_subtitle')"
      test-id-prefix="pnl-setting"
      data-testid="pnl-calculation-settings"
    >
      <template #header-action>
        <PnlActionLink
          :to="{ name: '/settings/accounting/' }"
          :disabled="disabled"
          size="sm"
          data-testid="pnl-edit-rules-settings-link"
        >
          {{ t('history.pnl.rules.edit_rules_and_settings') }}
        </PnlActionLink>
      </template>
    </AccountingSettingsDisplay>

    <TableFrame
      v-if="appliedRules.length > 0"
      data-testid="pnl-applied-rules-card"
    >
      <template #toolbar>
        <div class="flex flex-1 flex-wrap items-center justify-between gap-3">
          <div class="flex flex-wrap items-center gap-x-2 gap-y-0.5 min-w-0">
            <h2 class="text-base font-semibold text-rui-text">
              <button
                type="button"
                class="inline-flex items-center gap-2 text-left cursor-pointer"
                :aria-expanded="isRulesExpanded"
                data-testid="pnl-rules-toggle"
                @click="toggleRules()"
              >
                <RuiIcon
                  name="lu-chevron-down"
                  size="18"
                  class="shrink-0 text-rui-text-secondary transition-transform"
                  :class="{ '-rotate-90': !isRulesExpanded }"
                />
                <span>{{ t('history.pnl.rules.title') }}</span>
              </button>
            </h2>
            <span
              class="text-xs text-rui-text-secondary tabular-nums"
              data-testid="pnl-rules-summary"
            >
              {{ rulesSummary }}
            </span>
            <RuleCoverage />
          </div>

          <RuiTabs
            v-if="isRulesExpanded"
            v-model="activeFilter"
            variant="segmented"
            color="primary"
            data-testid="pnl-rules-filters"
          >
            <RuiTab
              v-for="tab in RULE_FILTER_TABS"
              :key="tab.value"
              :value="tab.value"
              :data-testid="tab.testId"
            >
              {{ t(tab.labelKey) }}
            </RuiTab>
          </RuiTabs>
        </div>
      </template>

      <RuiDataTable
        v-if="isRulesExpanded"
        v-model:sort="sort"
        :cols="ruleCols"
        :rows="filteredRules"
        :pagination="wholeTable"
        :global-items-per-page="false"
        row-attr="identifier"
        dense
        hide-pagination
        data-testid="pnl-applied-rules-table"
      >
        <template #item.scope="{ row }">
          <RuiChip
            size="xs"
            variant="tonal"
            :color="SCOPE_META[row.scope].color"
            class="whitespace-nowrap"
            data-testid="pnl-rule-scope-chip"
          >
            {{ t(SCOPE_META[row.scope].labelKey) }}
          </RuiChip>
        </template>

        <template #item.match="{ row }">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-1 py-0.5">
            <AccountingRuleEventCell
              :event-type="row.eventType"
              :event-subtype="row.eventSubtype"
            />
            <CounterpartyDisplay
              v-if="row.counterparty"
              :counterparty="row.counterparty"
              size="16px"
              class="whitespace-nowrap"
            />
            <span
              v-if="row.scope === PnlRuleScope.EVENT_OVERRIDE && row.eventIds?.length"
              class="text-xs font-medium text-rui-text-secondary tabular-nums"
              data-testid="pnl-rule-override-events"
            >
              {{ overrideEventsLabel(row) }}
            </span>
          </div>
        </template>

        <template #item.treatment="{ row }">
          <div
            class="flex flex-wrap items-center gap-1.5"
            data-testid="pnl-rule-treatment-chips"
          >
            <RuiChip
              size="xs"
              variant="tonal"
              :color="row.taxable ? 'success' : 'grey'"
              class="whitespace-nowrap"
            >
              {{ row.taxable ? t('history.pnl.rules.treatment.taxable') : t('history.pnl.rules.treatment.non_taxable') }}
            </RuiChip>
            <RuiChip
              v-if="row.countCostBasisPnl"
              size="xs"
              variant="tonal"
              color="info"
              class="whitespace-nowrap"
            >
              {{ t('history.pnl.rules.treatment.cost_basis_pnl') }}
            </RuiChip>
            <RuiChip
              v-if="row.countEntireAmountSpend"
              size="xs"
              variant="tonal"
              color="warning"
              class="whitespace-nowrap"
            >
              {{ t('history.pnl.rules.treatment.entire_spend') }}
            </RuiChip>
            <AccountingTreatmentChip
              v-if="row.accountingTreatment"
              :treatment="row.accountingTreatment"
            />
          </div>
        </template>

        <template #item.matchedEvents="{ row }">
          <span class="tabular-nums text-rui-text">
            {{ row.matchedEvents }}
          </span>
        </template>

        <template #item.pnlImpact="{ row }">
          <FiatDisplay
            :value="row.pnlImpact"
            :currency="settings.mainCurrency"
            pnl
            class="tabular-nums font-medium"
          />
        </template>

        <template #no-data>
          <div
            class="py-4 text-sm text-rui-text-secondary"
            data-testid="pnl-rules-empty"
          >
            {{ t('history.pnl.rules.empty') }}
          </div>
        </template>
      </RuiDataTable>
    </TableFrame>

    <div
      v-else-if="hasRealizedEvents"
      class="flex flex-wrap items-baseline gap-x-2 gap-y-1 rounded-rui-card border border-rui-divider bg-rui-surface px-4 py-3"
      data-testid="pnl-applied-rules-empty"
    >
      <h2 class="text-base font-semibold text-rui-text">
        {{ t('history.pnl.rules.title') }}
      </h2>
      <span
        class="text-sm text-rui-text-secondary"
        data-testid="pnl-rules-empty"
      >
        {{ t('history.pnl.rules.empty') }}
      </span>
      <RuleCoverage />
    </div>
  </div>
</template>
