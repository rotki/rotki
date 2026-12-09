<script setup lang="ts">
import { RuiTooltip } from '@rotki/ui-library';
import { storeToRefs } from 'pinia';
import { useI18n } from 'vue-i18n';
import { useBalanceRefreshState } from '@/modules/balances/use-balance-refresh-state';
import { useBlockchainBalanceStaleness } from '@/modules/balances/use-blockchain-balance-staleness';

const { t } = useI18n({ useScope: 'global' });

const { lastRefreshed, lastRefreshTimestamp } = useBlockchainBalanceStaleness();

/**
 * The caption names the oldest chain refresh, so while the database read lands chain by chain it
 * walks backwards ("2 minutes ago", then "last month"). It waits for the whole read instead.
 */
const { cachedLoadSettled } = storeToRefs(useBalanceRefreshState());
</script>

<template>
  <RuiTooltip
    v-if="lastRefreshTimestamp && cachedLoadSettled"
    class="self-start"
    :options="{ placement: 'bottom' }"
    :open-delay="400"
  >
    <template #activator>
      <span
        class="text-xs text-rui-text-secondary whitespace-nowrap"
        data-testid="dashboard-chains-updated"
      >
        {{ t('dashboard.refresh.balances_updated', { time: lastRefreshed }) }}
      </span>
    </template>
    {{ t('blockchain_balances.last_refresh_tooltip') }}
  </RuiTooltip>
</template>
