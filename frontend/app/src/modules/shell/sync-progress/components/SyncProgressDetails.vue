<script setup lang="ts">
import { useExternalApiKeys } from '@/modules/settings/api-keys/external/use-external-api-keys';
import { useSyncProgress } from '../use-sync-progress';
import ChainProgressList from './ChainProgressList.vue';
import DecodingProgressList from './DecodingProgressList.vue';
import LocationProgressList from './LocationProgressList.vue';
import ProtocolCacheProgressList from './ProtocolCacheProgressList.vue';

const { t } = useI18n({ useScope: 'global' });

const { loading: apiKeysLoading, useApiKey } = useExternalApiKeys();
const etherscanKey = useApiKey('etherscan');

// The free-Etherscan-key tip is only useful to users who have not set one up.
// Wait for the keys to load first, otherwise it briefly flashes for users who
// already have a key (getApiKey returns '' until the keys are fetched).
const showEtherscanHint = computed<boolean>(() => !get(apiKeysLoading) && !get(etherscanKey));

const {
  chains,
  completedChains,
  completedLocations,
  decoding,
  hasCancelledChains,
  hasCancelledDecoding,
  hasCancelledProtocolCache,
  hasFailedChains,
  hasWarnings,
  locations,
  protocolCache,
  totalChains,
  totalLocations,
  warnings,
} = useSyncProgress();

const hasChains = computed<boolean>(() => get(chains).length > 0);
const hasLocations = computed<boolean>(() => get(locations).length > 0);
const hasDecoding = computed<boolean>(() => get(decoding).length > 0);
const hasProtocolCache = computed<boolean>(() => get(protocolCache).length > 0);

const chainsComplete = computed<boolean>(() => get(completedChains) === get(totalChains) && get(totalChains) > 0);
const locationsComplete = computed<boolean>(() => get(completedLocations) === get(totalLocations) && get(totalLocations) > 0);

const decodingCompleted = computed<number>(() => get(decoding).filter(d => d.processed >= d.total || d.cancelled).length);
const decodingTotal = computed<number>(() => get(decoding).length);
const decodingComplete = computed<boolean>(() => get(decodingCompleted) === get(decodingTotal) && get(decodingTotal) > 0);

const protocolCacheCompleted = computed<number>(() => get(protocolCache).filter(p => p.processed >= p.total || p.cancelled).length);
const protocolCacheTotal = computed<number>(() => get(protocolCache).length);
const protocolCacheComplete = computed<boolean>(() => get(protocolCacheCompleted) === get(protocolCacheTotal) && get(protocolCacheTotal) > 0);

const chainsCompleteColor = computed<string>(() =>
  get(hasCancelledChains) || get(hasFailedChains) ? 'text-rui-warning' : 'text-rui-success',
);

const decodingCompleteColor = computed<string>(() =>
  get(hasCancelledDecoding) ? 'text-rui-warning' : 'text-rui-success',
);

const decodingCountColor = computed<string>(() =>
  get(decodingComplete) ? get(decodingCompleteColor) : 'text-rui-text-disabled',
);

const protocolCacheCompleteColor = computed<string>(() =>
  get(hasCancelledProtocolCache) ? 'text-rui-warning' : 'text-rui-success',
);

const protocolCacheCountColor = computed<string>(() =>
  get(protocolCacheComplete) ? get(protocolCacheCompleteColor) : 'text-rui-text-disabled',
);
</script>

<template>
  <div class="px-3 pb-4 space-y-5">
    <div class="pt-4 text-xs text-rui-text-secondary leading-snug">
      {{ t('sync_progress.explanation') }}
      <span v-if="showEtherscanHint">{{ t('sync_progress.explanation_etherscan_hint') }}</span>
    </div>
    <div v-if="hasChains">
      <div class="flex items-center gap-2 mb-2">
        <span class="text-xs font-medium text-rui-text-secondary">
          {{ t('sync_progress.transactions') }}
        </span>
        <span
          class="text-xs tabular-nums"
          :class="chainsComplete ? chainsCompleteColor : 'text-rui-text-disabled'"
        >
          {{ completedChains }}/{{ totalChains }}
        </span>
        <RuiIcon
          v-if="chainsComplete"
          name="lu-check"
          :class="chainsCompleteColor"
          size="12"
        />
      </div>
      <ChainProgressList :chains="chains" />
    </div>

    <div v-if="hasLocations">
      <div class="flex items-center gap-2 mb-2">
        <span class="text-xs font-medium text-rui-text-secondary">
          {{ t('sync_progress.events') }}
        </span>
        <span
          class="text-xs tabular-nums"
          :class="locationsComplete ? 'text-rui-success' : 'text-rui-text-disabled'"
        >
          {{ completedLocations }}/{{ totalLocations }}
        </span>
        <RuiIcon
          v-if="locationsComplete"
          name="lu-check"
          class="text-rui-success"
          size="12"
        />
      </div>
      <LocationProgressList :locations="locations" />
    </div>

    <div v-if="hasDecoding">
      <div class="flex items-center gap-2 mb-2">
        <span class="text-xs font-medium text-rui-text-secondary">
          {{ t('sync_progress.decoding') }}
        </span>
        <span
          class="text-xs tabular-nums"
          :class="decodingCountColor"
        >
          {{ decodingCompleted }}/{{ decodingTotal }}
        </span>
        <RuiIcon
          v-if="decodingComplete"
          name="lu-check"
          :class="decodingCompleteColor"
          size="12"
        />
      </div>
      <DecodingProgressList :decoding="decoding" />
    </div>

    <div v-if="hasProtocolCache">
      <div class="flex items-center gap-2 mb-2">
        <span class="text-xs font-medium text-rui-text-secondary">
          {{ t('sync_progress.protocol_cache') }}
        </span>
        <span
          class="text-xs tabular-nums"
          :class="protocolCacheCountColor"
        >
          {{ protocolCacheCompleted }}/{{ protocolCacheTotal }}
        </span>
        <RuiIcon
          v-if="protocolCacheComplete"
          name="lu-check"
          :class="protocolCacheCompleteColor"
          size="12"
        />
      </div>
      <ProtocolCacheProgressList :protocol-cache="protocolCache" />
    </div>

    <div v-if="hasWarnings">
      <div class="flex items-center gap-2 mb-2">
        <RuiIcon
          name="lu-circle-alert"
          class="text-rui-warning"
          size="14"
        />
        <span class="text-xs font-medium text-rui-text-secondary">
          {{ t('sync_progress.warnings.title') }}
        </span>
      </div>
      <ul class="space-y-1.5">
        <li
          v-for="warning in warnings"
          :key="`${warning.source}-${warning.key}`"
          class="text-xs text-rui-text-secondary leading-snug"
        >
          {{ warning.message }}
        </li>
      </ul>
    </div>
  </div>
</template>
