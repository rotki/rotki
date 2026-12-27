<script lang="ts" setup>
import type { RouteLocationRaw } from 'vue-router';
import { RuiButton } from '@rotki/ui-library';

defineOptions({
  inheritAttrs: false,
});

const { to, activeClass = '', exactActiveClass = '', replace = false, variant = 'link' } = defineProps<{
  to: RouteLocationRaw;
  activeClass?: string;
  exactActiveClass?: string;
  replace?: boolean;
  variant?: 'link' | 'default';
}>();

defineSlots<{
  default: () => unknown;
  prepend?: () => unknown;
}>();
</script>

<template>
  <RouterLink
    #default="{ href, navigate, isActive, isExactActive }"
    custom
    :to="to"
    :replace="replace"
    :active-class="activeClass"
    :exact-active-class="exactActiveClass"
  >
    <RuiButton
      tag="a"
      color="primary"
      :variant="variant"
      :class="{
        underline: variant === 'link',
        [activeClass]: isActive,
        [exactActiveClass]: isExactActive,
      }"
      :href="href"
      v-bind="$attrs"
      @click.exact="navigate($event)"
      @click.meta.prevent
      @click.ctrl.prevent
      @click.shift.prevent
    >
      <template
        v-if="$slots.prepend"
        #prepend
      >
        <slot name="prepend" />
      </template>
      <slot />
    </RuiButton>
  </RouterLink>
</template>
