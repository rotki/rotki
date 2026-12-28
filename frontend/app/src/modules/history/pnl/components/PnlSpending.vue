<script setup lang="ts">
import type { PnlReportSummary, PnlSummaryFilter } from '@/modules/history/pnl/types';
import { RuiButton } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed, ref, useId } from 'vue';
import { useI18n } from 'vue-i18n';
import { AssetAmountDisplay, FiatDisplay } from '@/modules/assets/amount-display/components';
import AssetDetails from '@/modules/assets/AssetDetails.vue';
import { PnlEventFilters } from '@/modules/history/pnl/pnl-filters';

type Spending = NonNullable<PnlReportSummary['spending']>;

const { currency, filter, spending, updating = false } = defineProps<{
  currency: string;
  filter?: PnlSummaryFilter;
  spending: Spending;
  updating?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });
const previewLimit = 3;
const listId = useId();
const expanded = ref<boolean>(false);
const filtered = computed<boolean>(() => Object.keys(PnlEventFilters.parse(filter ?? {})).length > 0);
const visibleAssets = computed<Spending['assets']>(() =>
  get(expanded) ? spending.assets : spending.assets.slice(0, previewLimit));
</script>

<template>
  <section
    v-if="filtered"
    class="flex flex-col gap-2 rounded-rui-card border border-rui-divider p-4"
    :class="{ 'opacity-60': updating }"
    :aria-busy="updating"
    :inert="updating"
    data-testid="pnl-spending"
  >
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <h2 class="font-semibold">
        {{ t('history.pnl.spending.title') }}
      </h2>
      <div
        class="flex flex-wrap items-baseline justify-end gap-x-3 gap-y-1 text-right"
        data-testid="pnl-spending-total"
      >
        <span
          v-if="spending.unpriced > 0"
          class="text-sm text-rui-text-secondary"
        >
          {{ spending.priced === 0 ? t('history.pnl.spending.no_prices') : t('history.pnl.spending.unpriced', { count: spending.unpriced }, spending.unpriced) }}
        </span>
        <FiatDisplay
          v-if="spending.priced > 0"
          :currency="currency"
          :value="spending.value"
          class="font-semibold tabular-nums"
        />
        <span
          v-else
          class="font-semibold"
        >
          {{ t('common.unknown') }}
        </span>
      </div>
    </div>
    <RuiButton
      v-if="spending.assets.length > previewLimit"
      class="self-start"
      variant="text"
      color="primary"
      size="sm"
      :aria-expanded="expanded"
      :aria-controls="listId"
      data-testid="pnl-spending-toggle"
      @click="expanded = !expanded"
    >
      {{ expanded ? t('common.actions.show_less') : t('account_balances.show_all_assets', { count: spending.assets.length }) }}
    </RuiButton>
    <ul
      :id="listId"
      class="flex max-h-80 flex-col gap-2 overflow-y-auto"
    >
      <li
        v-for="{ asset, amount } in visibleAssets"
        :key="asset"
        class="flex flex-wrap items-center justify-between gap-2"
        data-testid="pnl-spending-asset"
      >
        <AssetDetails :asset="asset" />
        <AssetAmountDisplay
          :amount="amount"
          :asset="asset"
          no-collection-parent
        />
      </li>
    </ul>
  </section>
</template>
