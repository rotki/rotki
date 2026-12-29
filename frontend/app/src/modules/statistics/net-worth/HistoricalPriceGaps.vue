<script setup lang="ts">
import { RuiButton, RuiCard, RuiDialog } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, onScopeDispose, ref, shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { delay } from '@/modules/core/common/async/async-utilities';
import { useSetting } from '@/modules/settings/use-setting';
import AssetSelect from '@/modules/shell/components/inputs/AssetSelect.vue';
import MissingDailyPrices from '@/modules/statistics/MissingDailyPrices.vue';
import { REQUEST_DELAY_MS } from '@/modules/statistics/pricing/backfill-pacing';
import { DAYS_PER_REQUEST, requestForDays } from '@/modules/statistics/pricing/backfill-plan';
import { useBackfillRequests } from '@/modules/statistics/pricing/use-backfill-requests';

const { missing } = defineProps<{
  missing: ReadonlyMap<string, readonly number[]>;
}>();

const { t } = useI18n({ useScope: 'global' });

const open = ref<boolean>(false);
const asset = ref<string>('');
const loading = ref<boolean>(false);
const feedback = ref<string>();
const manual = shallowRef<readonly number[]>();

const { runRequest } = useBackfillRequests();

const assets = computed<string[]>(() => Array.from(missing.keys()));
const days = computed<readonly number[]>(() => missing.get(get(asset)) ?? []);

function review(): void {
  set(manual, undefined);
  set(feedback, undefined);
  set(asset, get(assets)[0]);
  set(open, true);
}

let generation = 0;

function stopFetching(): void {
  generation++;
  set(loading, false);
  set(feedback, undefined);
}

async function fetchBatch(run: number, batch: readonly number[]): Promise<boolean> {
  const remaining = new Set(get(days));
  const request = requestForDays(get(asset), batch.filter(day => remaining.has(day)), true);
  if (!request)
    return true;

  const result = await runRequest(request, () => run === generation);
  if (run !== generation || result === 'cancelled' || result === 'stale')
    return false;
  if (result === 'ok')
    return true;

  set(feedback, result === 'rate-limited' ? t('historical_net_worth.rate_limited') : t('historical_net_worth.failed'));
  return false;
}

async function fetchPrices(): Promise<void> {
  const pending = get(days);
  if (pending.length === 0 || get(loading))
    return;

  const run = ++generation;
  set(loading, true);
  set(feedback, undefined);
  try {
    for (let i = 0; i < pending.length; i += DAYS_PER_REQUEST) {
      if (i > 0)
        await delay(REQUEST_DELAY_MS);
      if (run !== generation)
        return;

      if (!await fetchBatch(run, pending.slice(i, i + DAYS_PER_REQUEST)))
        return;
    }
    if (get(days).length > 0)
      set(feedback, t('historical_net_worth.unavailable'));
  }
  finally {
    if (run === generation)
      set(loading, false);
  }
}

watch([asset, open], stopFetching, { flush: 'sync' });
watch(useSetting('currencySymbol'), () => {
  set(open, false);
}, { flush: 'sync' });
onScopeDispose(stopFetching);
</script>

<template>
  <div
    v-if="missing.size > 0"
    class="flex flex-wrap gap-x-2 items-center px-2 text-xs text-rui-text-secondary"
  >
    <span>{{ t('historical_net_worth.missing', { count: missing.size }, missing.size) }}</span>
    <RuiButton
      variant="text"
      color="primary"
      size="sm"
      data-testid="history-prices-review"
      @click="review()"
    >
      {{ t('historical_net_worth.review') }}
    </RuiButton>
  </div>
  <RuiDialog
    v-model="open"
    max-width="600"
  >
    <MissingDailyPrices
      v-if="open && manual"
      :asset="asset"
      :days="manual"
      @close="open = false"
    />
    <RuiCard v-else-if="open">
      <template #header>
        {{ t('historical_net_worth.review') }}
      </template>
      <AssetSelect
        v-model="asset"
        :source="{ items: assets }"
        :disabled="loading"
        :label="t('common.asset')"
        data-testid="history-prices-asset"
      />
      <p class="text-sm text-rui-text-secondary">
        {{ t('historical_net_worth.privacy') }}
      </p>
      <p
        v-if="feedback"
        role="status"
        class="mt-2 text-sm text-rui-warning"
      >
        {{ feedback }}
      </p>
      <template #footer>
        <div class="flex w-full flex-wrap gap-2 justify-end">
          <RuiButton
            variant="text"
            data-testid="history-prices-close"
            @click="open = false"
          >
            {{ t('common.actions.close') }}
          </RuiButton>
          <RuiButton
            variant="outlined"
            :disabled="days.length === 0 || loading"
            data-testid="history-prices-manual"
            @click="manual = days"
          >
            {{ t('historical_net_worth.manual') }}
          </RuiButton>
          <RuiButton
            color="primary"
            :disabled="days.length === 0 || loading"
            :loading="loading"
            data-testid="history-prices-fetch"
            @click="fetchPrices()"
          >
            {{ t('historical_net_worth.fetch', { count: days.length }, days.length) }}
          </RuiButton>
        </div>
      </template>
    </RuiCard>
  </RuiDialog>
</template>
