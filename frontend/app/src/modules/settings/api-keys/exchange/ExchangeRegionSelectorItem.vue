<script setup lang="ts">
import type { ExchangeRegion } from '@/modules/core/common/location';
import { RuiIcon } from '@rotki/ui-library';
import Flag from '@/modules/shell/components/Flag.vue';

defineProps<{
  identifier: ExchangeRegion;
  label: string;
}>();
</script>

<template>
  <div class="flex items-center gap-3">
    <template v-if="identifier === 'global'">
      <RuiIcon
        name="lu-globe"
        size="18"
        class="mx-0.5 text-rui-text-secondary"
      />
    </template>
    <template v-else-if="identifier === 'eea' || identifier === 'europe'">
      <Flag iso="eu" />
    </template>
    <template v-else-if="identifier === 'us'">
      <Flag iso="us" />
    </template>
    <span>{{ label }}</span>
  </div>
</template>
