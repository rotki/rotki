<script setup lang="ts">
import type { RouteLocationRaw } from 'vue-router';
import { RuiIcon } from '@rotki/ui-library';

const {
  disabled = false,
  size = 'xs',
  to,
} = defineProps<{
  disabled?: boolean;
  size?: 'sm' | 'xs';
  to: RouteLocationRaw;
}>();

defineSlots<{
  default: () => unknown;
}>();
</script>

<template>
  <span
    v-if="disabled"
    role="link"
    aria-disabled="true"
    class="inline-flex items-center gap-1 font-medium text-rui-primary whitespace-nowrap cursor-default"
    :class="size === 'sm' ? 'text-sm' : 'text-xs'"
  >
    <slot />
    <RuiIcon
      name="lu-arrow-up-right"
      :size="size === 'sm' ? '16' : '14'"
    />
  </span>
  <RouterLink
    v-else
    :to="to"
    class="inline-flex items-center gap-1 font-medium text-rui-primary hover:underline whitespace-nowrap"
    :class="size === 'sm' ? 'text-sm' : 'text-xs'"
  >
    <slot />
    <RuiIcon
      name="lu-arrow-up-right"
      :size="size === 'sm' ? '16' : '14'"
    />
  </RouterLink>
</template>
