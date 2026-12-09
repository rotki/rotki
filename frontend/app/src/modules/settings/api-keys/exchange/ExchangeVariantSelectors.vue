<script setup lang="ts">
import type { ExchangeRegion } from '@/modules/core/common/location';
import { RuiMenuSelect } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { type MessageKey, msg } from '@/message-key';
import { KrakenAccountType } from '@/modules/balances/types/exchanges';
import { isKraken as kraken } from '@/modules/settings/api-keys/exchange/exchange-keys-form';
import ExchangeRegionSelectorItem from '@/modules/settings/api-keys/exchange/ExchangeRegionSelectorItem.vue';

const krakenAccountType = defineModel<KrakenAccountType | undefined>('krakenAccountType');

const region = defineModel<ExchangeRegion | undefined>('region');

const { location, regions = [] } = defineProps<{
  /** The exchange being connected, which decides the one selector shown, if any. */
  location: string;
  /** The exchange's own regions, the default one first. */
  regions?: readonly ExchangeRegion[];
}>();

const { t } = useI18n({ useScope: 'global' });

const isKraken = computed<boolean>(() => kraken(location));

/**
 * Spelled out per option rather than built by interpolation, so that adding one fails typecheck here
 * instead of silently falling back to the raw identifier, and so the keys stay visible to the i18n
 * lint rules. The same holds for the record below it.
 */
const KRAKEN_ACCOUNT_TYPE_KEYS: Record<KrakenAccountType, MessageKey> = {
  intermediate: msg.$t('backend_mappings.exchanges.kraken.type.intermediate'),
  pro: msg.$t('backend_mappings.exchanges.kraken.type.pro'),
  starter: msg.$t('backend_mappings.exchanges.kraken.type.starter'),
};

const REGION_KEYS: Record<ExchangeRegion, MessageKey> = {
  eea: msg.$t('backend_mappings.exchanges.region.eea'),
  europe: msg.$t('backend_mappings.exchanges.region.europe'),
  global: msg.$t('backend_mappings.exchanges.region.global'),
  us: msg.$t('backend_mappings.exchanges.region.us'),
};

const krakenAccountTypes = KrakenAccountType.options.map(item => ({
  identifier: item,
  label: t(KRAKEN_ACCOUNT_TYPE_KEYS[item]),
}));

const regionOptions = computed<{ identifier: ExchangeRegion; label: string }[]>(() =>
  regions.map(item => ({
    identifier: item,
    label: t(REGION_KEYS[item]),
  })),
);
</script>

<template>
  <RuiMenuSelect
    v-if="isKraken"
    v-model="krakenAccountType"
    data-testid="account-type"
    :options="krakenAccountTypes"
    :label="t('exchange_settings.inputs.kraken_account')"
    key-attr="identifier"
    text-attr="label"
  />

  <RuiMenuSelect
    v-if="regionOptions.length > 0"
    v-model="region"
    data-testid="region"
    :options="regionOptions"
    :label="t('exchange_keys_form.region')"
    key-attr="identifier"
    text-attr="label"
  >
    <template #selection="{ item }">
      <ExchangeRegionSelectorItem
        :identifier="item.identifier"
        :label="item.label"
      />
    </template>
    <template #item="{ item }">
      <ExchangeRegionSelectorItem
        :identifier="item.identifier"
        :label="item.label"
      />
    </template>
  </RuiMenuSelect>
</template>
