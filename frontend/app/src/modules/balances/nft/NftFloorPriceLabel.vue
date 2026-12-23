<script setup lang="ts">
import { RuiTooltip } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <RuiTooltip
    :options="{ placement: 'top' }"
    :open-delay="400"
    :class-names="{ tooltip: 'max-w-80' }"
    class="text-caption text-rui-text-secondary"
  >
    <template #activator>
      {{ t('nft_balance_table.floor_price') }}
    </template>
    {{ t('nft_balance_table.floor_price_hint') }}
  </RuiTooltip>
</template>
