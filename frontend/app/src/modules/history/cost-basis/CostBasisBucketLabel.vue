<script setup lang="ts">
import { RuiTooltip } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import BucketAccount from '@/modules/history/balances/BucketAccount.vue';
import { useHistoryEventCounterpartyMappings } from '@/modules/history/events/mapping/use-history-event-counterparty-mappings';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import LocationIcon from '@/modules/shell/components/display/LocationIcon.vue';

const { location, locationLabel, method, protocol } = defineProps<{
  location: string;
  locationLabel: string | null;
  method: string;
  protocol: string | null;
}>();

const { t } = useI18n({ useScope: 'global' });
const { costBasisMethodData, formatMethod } = useCostBasisMethod();
const { getChainName, matchChain } = useSupportedChains();
const { getBaseCounterpartyData } = useHistoryEventCounterpartyMappings();

/** The protocol holding the asset, or the wallet itself on a chain. An exchange has neither. */
const holder = computed<string | undefined>(() => {
  if (protocol)
    return getBaseCounterpartyData(protocol)?.label ?? protocol;
  return matchChain(location) ? t('accounting_overlay.wallet') : undefined;
});

/** The full name of the cost basis method, as the settings name it. */
const methodName = computed<string>(() => get(costBasisMethodData).find(option => option.identifier === method)?.label ?? method);
const country = computed<boolean>(() => method === CostBasisMethod.FRANCE || method === CostBasisMethod.CANADA);
</script>

<template>
  <div class="flex items-center gap-3">
    <div class="flex items-center gap-2 min-w-0 flex-1">
      <LocationIcon
        :item="location"
        icon
        size="20px"
        class="shrink-0"
      />
      <div class="flex flex-col min-w-0 leading-tight">
        <span class="text-sm font-medium truncate">{{ getChainName(location) }}</span>
        <div
          v-if="holder || locationLabel"
          class="flex items-center gap-1 min-w-0 text-xs text-rui-text-secondary"
          data-testid="cost-basis-bucket-holder"
        >
          <span
            v-if="holder"
            class="truncate"
          >
            {{ locationLabel ? `${holder} ·` : holder }}
          </span>
          <BucketAccount
            v-if="locationLabel"
            :account="locationLabel"
            :location="location"
          />
        </div>
      </div>
    </div>
    <RuiTooltip
      :open-delay="300"
      :options="{ placement: 'top' }"
    >
      <template #activator>
        <span
          class="shrink-0 rounded px-1.5 py-0.5 text-[0.625rem] font-semibold tracking-wider bg-rui-grey-100 dark:bg-rui-grey-800 text-rui-text-secondary dark:text-rui-text"
          :class="{ uppercase: !country }"
          data-testid="cost-basis-method"
        >
          {{ country ? formatMethod(method) : method }}
        </span>
      </template>
      {{ methodName }}
    </RuiTooltip>
  </div>
</template>
