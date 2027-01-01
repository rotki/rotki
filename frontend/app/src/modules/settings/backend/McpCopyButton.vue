<script setup lang="ts">
import { RuiButton, RuiIcon } from '@rotki/ui-library';
import CopyTooltip from '@/modules/shell/components/CopyTooltip.vue';

const { label, value } = defineProps<{
  label: string;
  value: string;
}>();
</script>

<template>
  <CopyTooltip :value="value">
    <RuiButton
      icon
      variant="text"
      size="sm"
      :aria-label="label"
    >
      <RuiIcon
        name="lu-copy"
        size="16"
      />
    </RuiButton>
    <template #label>
      {{ label }}
    </template>
  </CopyTooltip>
</template>
