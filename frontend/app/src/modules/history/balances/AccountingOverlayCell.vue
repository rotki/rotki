<script setup lang="ts">
import type { HistoricalBalanceStop } from '@/modules/history/balances/types';
import type { HistoryEventEntry } from '@/modules/history/events/schemas';
import { type BigNumber, HistoryEventEntryType } from '@rotki/common';
import { RuiButton, RuiIcon, RuiMenu, RuiSkeletonLoader, RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, onWatcherCleanup, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay } from '@/modules/assets/amount-display/components';
import AccountingOverlayBlocked from '@/modules/history/balances/AccountingOverlayBlocked.vue';
import AccountingOverlayBuckets from '@/modules/history/balances/AccountingOverlayBuckets.vue';
import AccountingOverlaySparkline from '@/modules/history/balances/AccountingOverlaySparkline.vue';
import { type AccountingOverlayBucket, EventOverlayStatus } from '@/modules/history/balances/use-accounting-overlay';
import { injectAccountingOverlay } from '@/modules/history/balances/use-accounting-overlay-context';
import { type EventDirection, getEventDirectionIcon, getEventDirectionTextClass } from '@/modules/history/events/event-direction';
import { useHistoryEventMappings } from '@/modules/history/events/mapping/use-history-event-mappings';

const { event } = defineProps<{ event: HistoryEventEntry }>();

/** The bucket the backend keeps Hyperliquid activity outside its EVM chain in. */
const HYPERCORE_BUCKET_PROTOCOL = 'bucket_hypercore';

const { t } = useI18n({ useScope: 'global' });
const modelBreakdownOpen = ref<boolean>(false);
const context = injectAccountingOverlay();
const { getEventTypeData } = useHistoryEventMappings();

const eventTypeData = getEventTypeData(() => event);
const direction = computed<EventDirection>(() => get(eventTypeData).direction);
const showDelta = computed<boolean>(() => get(direction) !== 'neutral' && event.amount.gt(0));

const enabled = computed<boolean>(() => !!context && get(context.enabled));
const account = computed<string | undefined>(() => event.locationLabel ?? undefined);
/**
 * The bucket protocol this event moved, so the breakdown can highlight that position.
 *
 * @remarks
 * Undefined means the plain wallet bucket. Gas reaches here as a counterparty but is paid out of
 * the wallet rather than a held protocol position, so it resolves to the wallet too. Hyperliquid
 * keeps what is not on its EVM chain in a bucket of its own.
 */
const eventProtocol = computed<string | undefined>(() => {
  const counterparty = 'counterparty' in event ? event.counterparty : undefined;
  if (event.location === 'hyperliquid' && !isEvmEntry(event.entryType))
    return HYPERCORE_BUCKET_PROTOCOL;
  if (!counterparty || counterparty === 'gas')
    return undefined;
  return counterparty;
});

function isEvmEntry(entryType: HistoryEventEntryType): boolean {
  return entryType === HistoryEventEntryType.EVM_EVENT || entryType === HistoryEventEntryType.EVM_SWAP_EVENT;
}

const status = computed<EventOverlayStatus | undefined>(() => {
  const acct = get(account);
  if (!context || !acct)
    return undefined;
  return context.overlay.statusFor(event.identifier);
});

const balance = computed<BigNumber | undefined>(() => {
  const acct = get(account);
  if (!context || !acct)
    return undefined;
  return context.overlay.balanceAfter(event.identifier);
});

const stop = computed<HistoricalBalanceStop | undefined>(() => {
  const acct = get(account);
  if (!context || !acct)
    return undefined;
  return context.overlay.stopFor(event.identifier);
});

const buckets = computed<AccountingOverlayBucket[]>(() => {
  const acct = get(account);
  if (!context || !acct)
    return [];
  return context.overlay.bucketsAt(event.identifier);
});

watch([enabled, account, () => event.identifier], ([isEnabled, acct, identifier]) => {
  if (context && isEnabled && acct)
    onWatcherCleanup(context.overlay.registerEvent(identifier));
}, { immediate: true });

/** Why this row shows a dash rather than a balance, or undefined once one is available. */
const placeholder = computed<string | undefined>(() => {
  if (!get(account))
    return t('accounting_overlay.no_account');
  if (get(status) === EventOverlayStatus.EMPTY || get(balance) === undefined)
    return t('accounting_overlay.no_balance');
  return undefined;
});
</script>

<template>
  <div
    v-if="enabled"
    class="w-32 xl:w-40 shrink-0 flex items-center justify-end text-sm"
    data-testid="accounting-overlay-cell"
  >
    <RuiSkeletonLoader
      v-if="status === EventOverlayStatus.LOADING"
      class="w-20 h-4"
    />

    <RuiTooltip
      v-else-if="status === EventOverlayStatus.PROCESSING"
      :open-delay="200"
    >
      <template #activator>
        <RuiIcon
          name="lu-loader"
          class="text-rui-warning"
          size="16"
        />
      </template>
      {{ t('accounting_overlay.processing') }}
    </RuiTooltip>

    <RuiTooltip
      v-else-if="status === EventOverlayStatus.ERROR"
      :open-delay="200"
    >
      <template #activator>
        <RuiIcon
          name="lu-circle-alert"
          class="text-rui-error"
          size="16"
        />
      </template>
      {{ t('accounting_overlay.error') }}
    </RuiTooltip>

    <AccountingOverlayBlocked
      v-else-if="status === EventOverlayStatus.BLOCKED && stop"
      :stop="stop"
      :asset="event.asset"
      :event-identifier="event.identifier"
    />

    <div
      v-else-if="placeholder"
      class="flex items-center justify-end gap-1.5"
    >
      <span class="text-rui-text-disabled">{{ t('accounting_overlay.no_data') }}</span>
      <RuiTooltip
        :open-delay="300"
        :options="{ placement: 'left' }"
      >
        <template #activator>
          <RuiIcon
            name="lu-info"
            size="14"
            class="text-rui-text-secondary cursor-help shrink-0 m-0.5"
          />
        </template>
        {{ placeholder }}
      </RuiTooltip>
    </div>

    <div
      v-else-if="balance !== undefined"
      class="flex items-center justify-end gap-1.5"
    >
      <div class="flex flex-col items-end leading-tight">
        <AssetAmountDisplay
          :amount="balance"
          :asset="event.asset"
          no-collection-parent
          class="font-medium"
        />
        <span
          v-if="showDelta"
          class="flex items-center gap-0.5 text-xs"
          :class="getEventDirectionTextClass(direction)"
          data-testid="overlay-delta"
        >
          <RuiIcon
            :name="getEventDirectionIcon(direction)"
            size="12"
          />
          <AssetAmountDisplay
            :amount="event.amount"
            no-collection-parent
          />
        </span>
      </div>
      <RuiMenu
        v-model="modelBreakdownOpen"
        class="flex"
        open-on-hover
        lazy
        :close-delay="200"
        :close-on-content-click="false"
        :options="{ placement: 'left', strategy: 'fixed', autoUpdate: { resize: false, scroll: false } }"
      >
        <template #activator="{ attrs }">
          <RuiButton
            variant="text"
            icon
            size="sm"
            class="p-0.5! shrink-0"
            :aria-label="t('accounting_overlay.show_breakdown')"
            v-bind="attrs"
          >
            <RuiIcon
              name="lu-info"
              size="14"
              class="text-rui-text-secondary"
            />
          </RuiButton>
        </template>
        <div class="p-4 flex flex-col gap-4">
          <AccountingOverlaySparkline
            v-if="modelBreakdownOpen"
            :event="event"
            :balance="balance"
          />
          <AccountingOverlayBuckets
            :buckets="buckets"
            :asset="event.asset"
            :timestamp="event.timestamp"
            :account="account"
            :event-location="event.location"
            :event-protocol="eventProtocol"
          />
        </div>
      </RuiMenu>
    </div>
  </div>
</template>
