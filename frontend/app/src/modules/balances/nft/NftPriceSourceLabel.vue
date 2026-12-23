<script setup lang="ts">
import type { NftPriceSource } from '@/modules/assets/nfts';
import { RuiTooltip } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';

const { source } = defineProps<{
  source: NftPriceSource;
}>();

const { t } = useI18n({ useScope: 'global' });

const label = computed<{ name: string; hint: string }>(() => {
  switch (source) {
    case 'floor':
      return {
        hint: t('nft_balance_table.price_source.floor_hint'),
        name: t('nft_balance_table.price_source.floor'),
      };
    case 'opensea_floor':
      return {
        hint: t('nft_balance_table.price_source.opensea_floor_hint'),
        name: t('nft_balance_table.price_source.opensea_floor'),
      };
    case 'opensea_last_sale':
      return {
        hint: t('nft_balance_table.price_source.opensea_last_sale_hint'),
        name: t('nft_balance_table.price_source.opensea_last_sale'),
      };
    default:
      return {
        hint: t('nft_balance_table.price_source.opensea_hint'),
        name: t('nft_balance_table.price_source.opensea'),
      };
  }
});
</script>

<template>
  <RuiTooltip
    :options="{ placement: 'top' }"
    :open-delay="400"
    :class-names="{ tooltip: 'max-w-80' }"
    class="text-caption text-rui-text-secondary"
  >
    <template #activator>
      {{ label.name }}
    </template>
    {{ label.hint }}
  </RuiTooltip>
</template>
