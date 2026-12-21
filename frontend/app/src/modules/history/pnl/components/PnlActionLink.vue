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

const emit = defineEmits<{
  navigate: [];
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
    class="inline-flex min-h-6 items-center gap-1 rounded-sm font-medium text-rui-link whitespace-nowrap cursor-default"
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
    class="inline-flex min-h-6 items-center gap-1 rounded-sm font-medium text-rui-link hover:underline focus-visible:focus-ring whitespace-nowrap"
    :class="size === 'sm' ? 'text-sm' : 'text-xs'"
    @click="emit('navigate')"
  >
    <slot />
    <RuiIcon
      name="lu-arrow-up-right"
      :size="size === 'sm' ? '16' : '14'"
    />
  </RouterLink>
</template>
