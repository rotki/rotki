<script setup lang="ts">
import type { PnlUnruledEvent } from '@/modules/history/pnl/types';
import type { AccountingRuleEntry, AccountingRuleIdentifier } from '@/modules/settings/types/accounting';
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { groupBy } from 'es-toolkit';
import { computed, defineAsyncComponent, nextTick, ref, useTemplateRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import PnlUnruledGroup from '@/modules/history/pnl/components/PnlUnruledGroup.vue';
import AccountingRuleFormDialog from '@/modules/settings/accounting/rule/AccountingRuleFormDialog.vue';
import { getPlaceholderRule } from '@/modules/settings/settings-utils';

const { disabled = false, events } = defineProps<{
  disabled?: boolean;
  events: PnlUnruledEvent[];
}>();

const emit = defineEmits<{
  'dialog-open': [open: boolean];
  'saved': [];
}>();

const GROUPS_PER_PAGE = 5;

const AccountingRuleEventsDialog = defineAsyncComponent(async () => import('@/modules/settings/accounting/rule/AccountingRuleEventsDialog.vue'));

const { t } = useI18n({ useScope: 'global' });

const toggle = useTemplateRef<HTMLButtonElement>('toggle');
const expanded = ref<boolean>(false);
const visibleGroups = ref<number>(GROUPS_PER_PAGE);
const rule = ref<AccountingRuleEntry>();
const inspectId = ref<number>();
let opener: HTMLElement | undefined;

const groups = computed<Array<[string, PnlUnruledEvent[]]>>(() => Object.entries(
  groupBy(events, event => JSON.stringify([event.eventType, event.eventSubtype, event.counterparty])),
).sort(([, a], [, b]) => b.length - a.length));

/** A blank counterparty is the fallback for every unmatched event with this type and subtype. */
const matches = computed<number>(() => {
  const draft = get(rule);
  if (!draft)
    return 0;

  if (draft.eventIds) {
    const ids = new Set(draft.eventIds);
    return events.filter(event =>
      event.eventType === draft.eventType
      && event.eventSubtype === draft.eventSubtype
      && (!draft.counterparty || event.counterparty === draft.counterparty)
      && ids.has(event.eventIdentifier),
    ).length;
  }

  return get(groups).reduce((total, [, group]) => {
    const sample = group[0];
    return sample.eventType === draft.eventType
      && sample.eventSubtype === draft.eventSubtype
      && (!draft.counterparty || sample.counterparty === draft.counterparty)
      ? total + group.length
      : total;
  }, 0);
});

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
  <div
    class="flex flex-col gap-2"
    data-testid="pnl-unruled-row"
  >
    <div
      v-if="events.length > 0"
      class="flex flex-wrap items-center justify-between gap-2"
    >
      <span>{{ t('history.pnl.health.unruled_events', { count: events.length }, events.length) }}</span>
      <button
        ref="toggle"
        type="button"
        class="inline-flex min-h-6 cursor-pointer items-center gap-1 rounded-sm text-xs font-medium text-rui-link hover:underline focus-visible:focus-ring"
        :aria-expanded="expanded"
        :disabled="disabled"
        data-testid="pnl-unruled-toggle"
        @click="expanded = !expanded"
      >
        {{ expanded ? t('history.pnl.unruled.collapse') : t('history.pnl.unruled.review') }}
        <RuiIcon
          :name="expanded ? 'lu-chevron-up' : 'lu-chevron-down'"
          size="14"
        />
      </button>
    </div>

    <div
      v-if="expanded && events.length > 0"
      class="flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-3 text-rui-text"
      data-testid="pnl-unruled-review"
    >
      <p class="text-sm text-rui-text-secondary">
        {{ t('history.pnl.unruled.treatment') }}
      </p>
      <PnlUnruledGroup
        v-for="[key, group] in groups.slice(0, visibleGroups)"
        :key="key"
        :events="group"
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
      @close="inspectId = undefined"
    />

    <AccountingRuleFormDialog
      v-model="rule"
      :event-ids="rule?.eventIds ?? undefined"
      :loading="disabled || matches === 0"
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
      </template>
    </AccountingRuleFormDialog>
  </div>
</template>
