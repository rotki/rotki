<script setup lang="ts">
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { useLocations } from '@/modules/core/common/use-locations';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import { useScramble } from '@/modules/settings/use-scramble';
import HashLink from '@/modules/shell/components/HashLink.vue';

const { compact = false, isExchange = false, location, locationLabel = null } = defineProps<{
  compact?: boolean;
  isExchange?: boolean;
  location: string;
  locationLabel?: string | null;
}>();

const { t } = useI18n({ useScope: 'global' });

const { useLocationData } = useLocations();
const { matchChain } = useSupportedChains();
const { scrambleData } = useScramble();
const locationData = useLocationData(() => location);

/** Only a blockchain account's label is an address; an exchange or import label is a plain name. */
const isChainAccount = computed<boolean>(() => matchChain(location) !== undefined);
const locationName = computed<string>(() => get(locationData)?.name ?? location);
</script>

<template>
  <span :class="compact ? 'font-medium text-rui-text' : 'font-semibold text-rui-text'">
    {{ locationName }}
  </span>
  <HashLink
    v-if="locationLabel && isChainAccount"
    :text="locationLabel"
    :location="location"
    :size="compact ? '12' : undefined"
    :reveal-actions="!compact"
  />
  <span
    v-else-if="locationLabel && !scrambleData"
    class="text-rui-text-secondary"
    data-testid="reconciliation-account-label"
  >
    {{ locationLabel }}
  </span>
  <span
    v-else-if="!locationLabel"
    class="text-rui-text-secondary"
    data-testid="reconciliation-account-fallback-label"
  >
    {{ isExchange ? t('data_issues.reconciliation.no_exchange_label') : t('data_issues.reconciliation.no_account_label') }}
  </span>
</template>
