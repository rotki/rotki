<script setup lang="ts">
import type { PnlUnruledEventGroup } from '@/modules/history/pnl/types';
import type { AccountingRuleEntry, AccountingRuleIdentifier } from '@/modules/settings/types/accounting';
import { RuiButton, RuiCheckbox, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, defineAsyncComponent, nextTick, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCountFormatter } from '@/modules/assets/amount-display/use-count-formatter';
import PnlUnruledGroup from '@/modules/history/pnl/components/PnlUnruledGroup.vue';
import AccountingRuleFormDialog from '@/modules/settings/accounting/rule/AccountingRuleFormDialog.vue';
import { getPlaceholderRule } from '@/modules/settings/settings-utils';

const expanded = defineModel<boolean>('expanded', { default: false });

const { disabled = false, groups, totalCount } = defineProps<{
  disabled?: boolean;
  groups: PnlUnruledEventGroup[];
  totalCount?: number;
}>();

const emit = defineEmits<{
  'dialog-open': [open: boolean];
  'saved': [];
}>();

const GROUPS_PER_PAGE = 5;

const AccountingRuleEventsDialog = defineAsyncComponent(async () => import('@/modules/settings/accounting/rule/AccountingRuleEventsDialog.vue'));

const { t } = useI18n({ useScope: 'global' });
const { formatCount } = useCountFormatter();

const toggle = useTemplateRef<HTMLButtonElement>('toggle');
const visibleGroups = ref<number>(GROUPS_PER_PAGE);
const rule = ref<AccountingRuleEntry>();
const confirmUntaxed = ref<boolean>(false);
const inspectId = ref<number>();
let opener: HTMLElement | undefined;

const unruledTotal = computed<number>(() => totalCount ?? groups.reduce((sum, group) => sum + group.count, 0));

const needsConfirmation = computed<boolean>(() => {
  const draft = get(rule);
  return !!draft && !draft.accountingTreatment
    && [draft.taxable, draft.countEntireAmountSpend, draft.countCostBasisPnl].every(option => !option.value && !option.linkedSetting);
});

/** A blank counterparty is the fallback for every unmatched event with this type and subtype. */
const matches = computed<number>(() => {
  const draft = get(rule);
  if (!draft)
    return 0;

  if (draft.eventIds) {
    const ids = new Set(draft.eventIds);
    return groups.reduce((total, group) => {
      if (
        group.eventType !== draft.eventType
        || group.eventSubtype !== draft.eventSubtype
        || (draft.counterparty && group.counterparty !== draft.counterparty)
      ) {
        return total;
      }
      return total + group.events.filter(event => ids.has(event.eventIdentifier)).length;
    }, 0);
  }

  if (!draft.counterparty) {
    const match = groups.find(group => group.eventType === draft.eventType && group.eventSubtype === draft.eventSubtype);
    if (match?.defaultRuleCount !== undefined)
      return match.defaultRuleCount;
  }

  return groups.reduce((total, group) => (
    group.eventType === draft.eventType
    && group.eventSubtype === draft.eventSubtype
    && (!draft.counterparty || group.counterparty === draft.counterparty)
      ? total + group.count
      : total
  ), 0);
});

function groupKey(group: PnlUnruledEventGroup): string {
  return JSON.stringify([group.eventType, group.eventSubtype, group.counterparty]);
}

function review(): void {
  if (disabled)
    return;

  set(expanded, true);
  get(toggle)?.focus({ preventScroll: true });
  get(toggle)?.scrollIntoView({ block: 'center' });
}

function createRule(identifier: AccountingRuleIdentifier): void {
  if (!disabled)
    set(rule, { ...getPlaceholderRule(), ...identifier });
}

watch(rule, () => {
  set(confirmUntaxed, false);
});

watch(() => !!get(rule) || get(inspectId) !== undefined, async (open) => {
  emit('dialog-open', open);
  if (open) {
    opener = document.activeElement instanceof HTMLElement ? document.activeElement : undefined;
    return;
  }
  const target = opener;
  opener = undefined;
  await nextTick();
  if (!disabled && target?.isConnected)
    target.focus({ preventScroll: true });
});

defineExpose({ review });
</script>

<template>
  <li
    class="col-span-2 grid grid-cols-subgrid items-baseline"
    data-testid="pnl-unruled-row"
  >
    <template v-if="groups.length > 0">
      <span class="font-medium text-right tabular-nums">{{ formatCount(unruledTotal) }}</span>
      <div class="flex flex-col items-start gap-x-4 sm:flex-row sm:items-baseline sm:justify-between">
        <span>{{ t('history.pnl.health.unruled_events', unruledTotal) }}</span>
        <button
          ref="toggle"
          type="button"
          class="inline-flex min-h-6 shrink-0 cursor-pointer items-center gap-1 rounded-sm text-sm font-medium text-rui-link hover:underline focus-visible:focus-ring"
          :aria-expanded="expanded"
          :disabled="disabled"
          data-testid="pnl-unruled-toggle"
          @click="expanded = !expanded"
        >
          {{ expanded ? t('history.pnl.unruled.collapse') : t('history.pnl.unruled.review') }}
          <RuiIcon
            :name="expanded ? 'lu-chevron-up' : 'lu-chevron-down'"
            size="16"
          />
        </button>
      </div>
    </template>

    <div
      v-if="expanded && groups.length > 0"
      class="col-span-2 mt-1 flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-3 text-rui-text"
      data-testid="pnl-unruled-review"
    >
      <p class="text-sm text-rui-text-secondary">
        {{ t('history.pnl.unruled.treatment') }}
      </p>
      <PnlUnruledGroup
        v-for="group in groups.slice(0, visibleGroups)"
        :key="groupKey(group)"
        :group="group"
        :disabled="disabled"
        @create-rule="createRule($event)"
        @inspect="inspectId = $event"
      />
      <RuiButton
        v-if="groups.length > visibleGroups"
        variant="text"
        size="sm"
        :disabled="disabled"
        data-testid="pnl-unruled-more-groups"
        @click="visibleGroups += GROUPS_PER_PAGE"
      >
        {{ t('history.pnl.unruled.more_groups', { shown: visibleGroups, total: groups.length }) }}
      </RuiButton>
    </div>

    <AccountingRuleEventsDialog
      v-if="inspectId !== undefined"
      :event-ids="[inspectId]"
      :title="t('history.pnl.unruled.event_details')"
      @close="inspectId = undefined"
    />

    <AccountingRuleFormDialog
      v-model="rule"
      :event-ids="rule?.eventIds ?? undefined"
      :loading="disabled || matches === 0 || (needsConfirmation && !confirmUntaxed)"
      @refresh="emit('saved')"
    >
      <template
        v-if="rule"
        #subtitle
      >
        <div
          role="status"
          data-testid="pnl-unruled-preview"
        >
          <template v-if="matches === 0">
            {{ rule.eventIds ? t('history.pnl.unruled.event_changed') : t('history.pnl.unruled.no_matches') }}
          </template>
          <template v-else-if="rule.eventIds">
            {{ t('history.pnl.unruled.only_event', { id: rule.eventIds[0] }) }}
          </template>
          <template v-else>
            {{ t('history.pnl.unruled.preview', { count: matches }, matches) }}
            {{ rule.counterparty ? t('history.pnl.unruled.scope_protocol') : t('history.pnl.unruled.scope_default') }}
          </template>
        </div>
        <RuiCheckbox
          v-if="matches > 0 && needsConfirmation"
          v-model="confirmUntaxed"
          size="sm"
          color="primary"
          details="hidden"
          data-testid="pnl-unruled-confirm-untaxed"
        >
          {{ t('history.pnl.unruled.confirm_untaxed') }}
        </RuiCheckbox>
      </template>
    </AccountingRuleFormDialog>
  </li>
</template>
