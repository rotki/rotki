<script setup lang="ts">
import type { PnlUnruledEvent, PnlUnruledEventGroup } from '@/modules/history/pnl/types';
import type { AccountingRuleIdentifier } from '@/modules/settings/types/accounting';
import { RuiButton } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, ref, useId } from 'vue';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay } from '@/modules/assets/amount-display/components';
import { formatUtcDate } from '@/modules/history/pnl/pnl-period';
import AccountingRuleEventCell from '@/modules/settings/accounting/rule/AccountingRuleEventCell.vue';
import { useScramble } from '@/modules/settings/use-scramble';
import CopyTooltip from '@/modules/shell/components/CopyTooltip.vue';
import CounterpartyDisplay from '@/modules/shell/components/display/CounterpartyDisplay.vue';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { disabled, group } = defineProps<{
  disabled: boolean;
  group: PnlUnruledEventGroup;
}>();

const emit = defineEmits<{
  'create-rule': [rule: AccountingRuleIdentifier];
  'inspect': [eventId: number];
}>();

const { locale, t } = useI18n({ useScope: 'global' });
const { scrambleTimestamp, shouldShowAmount } = useScramble();

const groupId = useId();
const visibleEvents = ref<number>(1);

const events = computed<(PnlUnruledEvent & { time: string })[]>(() =>
  group.events.slice(0, get(visibleEvents)).map((event) => {
    const date = new Date(scrambleTimestamp(event.timestamp, true));
    const time = date.toISOString().slice(11, date.getUTCMilliseconds() ? 23 : 19);
    return { ...event, time: `${formatUtcDate(date, get(locale))} ${time} · UTC` };
  }));

function createRule(eventId?: number): void {
  const { eventType, eventSubtype, counterparty } = group;
  emit('create-rule', {
    counterparty,
    eventSubtype,
    eventType,
    ...(eventId !== undefined ? { eventIds: [eventId] } : {}),
  });
}
</script>

<template>
  <section
    class="flex flex-col gap-2 border-t border-rui-divider pt-3"
    :aria-labelledby="groupId"
    data-testid="pnl-unruled-group"
  >
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div
        :id="groupId"
        class="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-1"
      >
        <AccountingRuleEventCell
          :event-type="group.eventType"
          :event-subtype="group.eventSubtype"
        />
        <CounterpartyDisplay
          v-if="group.counterparty"
          :counterparty="group.counterparty"
          size="16px"
        />
        <span
          v-else
          class="text-xs text-rui-text-secondary"
        >
          {{ t('history.pnl.unruled.no_counterparty') }}
        </span>
        <span class="text-xs tabular-nums text-rui-text-secondary">
          {{ t('history.pnl.unruled.count', { count: group.count }, group.count) }}
        </span>
      </div>
      <RuiButton
        size="sm"
        variant="outlined"
        :aria-describedby="groupId"
        :disabled="disabled"
        data-testid="pnl-unruled-general"
        @click="createRule()"
      >
        {{ t('history.pnl.unruled.add_general') }}
      </RuiButton>
    </div>

    <ul class="flex flex-col gap-1">
      <li
        v-for="event in events"
        :key="event.eventIdentifier"
        class="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm tabular-nums"
        data-testid="pnl-unruled-event"
      >
        <button
          type="button"
          class="min-h-6 cursor-pointer rounded-sm text-rui-link hover:underline focus-visible:focus-ring"
          :disabled="disabled"
          data-testid="pnl-unruled-inspect"
          @click="emit('inspect', event.eventIdentifier)"
        >
          {{ t('history.pnl.rules.event_id_single', { id: event.eventIdentifier }) }}
        </button>
        <CopyTooltip
          :value="event.time"
          :class="{ blur: !shouldShowAmount }"
        >
          {{ event.time }}
        </CopyTooltip>
        <LocationIcon
          :item="event.location"
          horizontal
          size="16px"
        />
        <AssetAmountDisplay
          :asset="event.asset"
          :amount="event.amount"
          :decimals="event.amount.decimalPlaces() ?? 0"
          no-collection-parent
        />
        <RuiButton
          size="sm"
          variant="text"
          class="ml-auto"
          :disabled="disabled"
          :aria-label="t('history.pnl.unruled.add_specific_label', { id: event.eventIdentifier })"
          data-testid="pnl-unruled-specific"
          @click="createRule(event.eventIdentifier)"
        >
          {{ t('history.pnl.unruled.add_specific') }}
        </RuiButton>
      </li>
    </ul>

    <RuiButton
      v-if="group.events.length > visibleEvents"
      size="sm"
      variant="text"
      class="self-start"
      :aria-describedby="groupId"
      :disabled="disabled"
      data-testid="pnl-unruled-more-events"
      @click="visibleEvents += 10"
    >
      {{ t('history.pnl.unruled.more_events', { shown: visibleEvents, total: group.count }) }}
    </RuiButton>
    <p
      v-else-if="group.count > group.events.length"
      class="text-xs text-rui-text-secondary"
      data-testid="pnl-unruled-group-truncated"
    >
      {{ t('history.pnl.unruled.latest_events', { shown: group.events.length, total: group.count }) }}
    </p>
  </section>
</template>
