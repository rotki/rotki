<script setup lang="ts">
import {
  type DataTableColumn,
  RuiChip,
  RuiDataTable,
  RuiIcon,
  RuiTab,
  RuiTabs,
  type TablePaginationData,
} from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, ref } from 'vue';
import { useI18n } from 'vue-i18n';
import { FiatDisplay } from '@/modules/assets/amount-display/components';
import TableFrame from '@/modules/core/table/TableFrame.vue';
import PnlCalculationSettingsGrid from '@/modules/history/pnl/components/PnlCalculationSettingsGrid.vue';
import { type PnlAppliedRule, type PnlCostBasisSettings, PnlRuleScope } from '@/modules/history/pnl/types';
import AccountingRuleEventCell from '@/modules/settings/accounting/rule/AccountingRuleEventCell.vue';
import AccountingTreatmentChip from '@/modules/settings/accounting/rule/AccountingTreatmentChip.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';

const { appliedRules, profitCurrency, settings, unruledEventsCount } = defineProps<{
  settings: PnlCostBasisSettings;
  appliedRules: PnlAppliedRule[];
  unruledEventsCount: number;
  profitCurrency: string;
}>();

const RulesFilter = {
  ALL: 'all',
  EVENT_OVERRIDES: 'event_overrides',
  TAXABLE: 'taxable',
} as const;

type RulesFilter = typeof RulesFilter[keyof typeof RulesFilter];

const RULES_AUTO_EXPAND_LIMIT = 15;

const { t } = useI18n({ useScope: 'global' });

const isRulesExpanded = ref<boolean>(appliedRules.length <= RULES_AUTO_EXPAND_LIMIT);
const activeFilter = ref<RulesFilter>(RulesFilter.ALL);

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

/** Single page covering every rendered row so RuiDataTable does not clip past 10 rows. */
const wholeTable = computed<TablePaginationData>(() => ({
  limit: Math.max(get(filteredRules).length, 1),
  page: 1,
  total: get(filteredRules).length,
}));

const ruleCols = computed<DataTableColumn<PnlAppliedRule>[]>(() => [
  { class: 'whitespace-nowrap w-px', key: 'scope', label: t('history.pnl.rules.columns.scope') },
  { class: 'min-w-56', key: 'match', label: t('history.pnl.rules.columns.event_match') },
  { class: 'min-w-48', key: 'treatment', label: t('history.pnl.rules.columns.treatment') },
  { align: 'end', class: 'whitespace-nowrap', key: 'matchedEvents', label: t('history.pnl.rules.columns.matched_events') },
  { align: 'end', class: 'whitespace-nowrap', key: 'pnlImpact', label: t('history.pnl.rules.columns.pnl_impact') },
]);

function toggleRules(): void {
  set(isRulesExpanded, !get(isRulesExpanded));
}

function scopeChipColor(scope: PnlRuleScope): 'grey' | 'info' | 'warning' {
  switch (scope) {
    case PnlRuleScope.PROTOCOL:
      return 'info';
    case PnlRuleScope.EVENT_OVERRIDE:
      return 'warning';
    case PnlRuleScope.DEFAULT:
    default:
      return 'grey';
  }
}

function scopeLabel(scope: PnlRuleScope): string {
  switch (scope) {
    case PnlRuleScope.PROTOCOL:
      return t('history.pnl.rules.scope.protocol');
    case PnlRuleScope.EVENT_OVERRIDE:
      return t('history.pnl.rules.scope.event_override');
    case PnlRuleScope.DEFAULT:
    default:
      return t('history.pnl.rules.scope.default');
  }
}

function overrideEventsLabel(rule: PnlAppliedRule): string | undefined {
  if (rule.scope !== PnlRuleScope.EVENT_OVERRIDE || !rule.eventIds || rule.eventIds.length === 0)
    return undefined;

  if (rule.eventIds.length === 1)
    return t('history.pnl.rules.event_id_single', { id: rule.eventIds[0] });

  return t('history.pnl.rules.event_ids_multiple', { count: rule.eventIds.length });
}
</script>

<template>
  <div
    class="flex flex-col gap-6"
    data-testid="pnl-rules-and-settings-section"
  >
    <PnlCalculationSettingsGrid :settings="settings" />

    <TableFrame data-testid="pnl-applied-rules-card">
      <template #toolbar>
        <div class="flex flex-1 flex-wrap items-center justify-between gap-3">
          <button
            type="button"
            class="flex items-center gap-2 text-left cursor-pointer min-w-0"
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
            <div class="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 min-w-0">
              <h2 class="text-base font-semibold text-rui-text">
                {{ t('history.pnl.rules.title') }}
              </h2>
              <span
                class="text-xs text-rui-text-secondary tabular-nums"
                data-testid="pnl-rules-summary"
              >
                {{ rulesSummary }}
              </span>
              <span
                v-if="unruledEventsCount > 0"
                class="text-xs text-rui-text-secondary"
                data-testid="pnl-rules-unruled-note"
              >
                {{ t('history.pnl.rules.unruled_note', { count: unruledEventsCount }, unruledEventsCount) }}
              </span>
            </div>
          </button>

          <RuiTabs
            v-if="isRulesExpanded"
            v-model="activeFilter"
            variant="segmented"
            color="primary"
            data-testid="pnl-rules-filters"
          >
            <RuiTab
              :value="RulesFilter.ALL"
              data-testid="pnl-rules-filter-all"
            >
              {{ t('history.pnl.rules.filters.all') }}
            </RuiTab>
            <RuiTab
              :value="RulesFilter.TAXABLE"
              data-testid="pnl-rules-filter-taxable"
            >
              {{ t('history.pnl.rules.filters.taxable') }}
            </RuiTab>
            <RuiTab
              :value="RulesFilter.EVENT_OVERRIDES"
              data-testid="pnl-rules-filter-overrides"
            >
              {{ t('history.pnl.rules.filters.event_overrides') }}
            </RuiTab>
          </RuiTabs>
        </div>
      </template>

      <RuiDataTable
        v-if="isRulesExpanded"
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
            :color="scopeChipColor(row.scope)"
            class="whitespace-nowrap"
            data-testid="pnl-rule-scope-chip"
          >
            {{ scopeLabel(row.scope) }}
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
              v-if="overrideEventsLabel(row)"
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
            :currency="profitCurrency"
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
  </div>
</template>
