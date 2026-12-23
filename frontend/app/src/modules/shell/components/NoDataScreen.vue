<script setup lang="ts">
import { RuiIcon, type RuiIcons, useBreakpoint } from '@rotki/ui-library';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import FullSizeContent from '@/modules/shell/components/FullSizeContent.vue';
import RotkiLogo from '@/modules/shell/components/RotkiLogo.vue';

const { full = false, icon, variant = 'default' } = defineProps<{
  full?: boolean;
  /** When set (and no `logo` slot is provided), renders this icon instead of the rotki logo. */
  icon?: RuiIcons;
  /** Tints the badge and icon. `success` signals a healthy/all-clear state. */
  variant?: 'default' | 'success';
}>();

defineSlots<{
  logo: () => any;
  title: () => any;
  default: () => any;
  /** Buttons that take the user to where the screen can be filled. */
  actions: () => any;
}>();

const { isMdAndUp } = useBreakpoint();

/**
 * An icon sits in a small tinted badge, so that the title leads the screen. Only the rotki logo,
 * used without an icon, keeps the large circle.
 */
const badgeClasses = computed<string>(() => {
  if (icon) {
    return variant === 'success'
      ? 'size-14 bg-rui-success/10 text-rui-success dark:bg-rui-success/15'
      : 'size-14 bg-rui-primary/10 text-rui-primary dark:bg-rui-primary/15 dark:text-rui-primary-lighter';
  }
  return `bg-rui-grey-200 dark:bg-rui-grey-900 ${get(isMdAndUp) ? 'size-64 p-16' : 'size-48 p-8'}`;
});
</script>

<template>
  <FullSizeContent
    class="px-4"
    :class="{ 'h-auto! py-16!': !full }"
  >
    <div
      class="mb-5 flex shrink-0 items-center justify-center rounded-full"
      :class="badgeClasses"
    >
      <slot name="logo">
        <RuiIcon
          v-if="icon"
          :name="icon"
          size="28"
        />
        <RotkiLogo
          v-else
          :size="isMdAndUp ? 8 : 4"
          unique-key="3"
        />
      </slot>
    </div>
    <h2
      v-if="$slots.title"
      class="text-h6 font-medium text-rui-text"
    >
      <slot name="title" />
    </h2>
    <div
      v-if="$slots.default"
      class="mt-2 max-w-md text-body-2 text-rui-text-secondary"
    >
      <slot />
    </div>
    <div
      v-if="$slots.actions"
      class="mt-6 flex flex-wrap justify-center gap-3"
    >
      <slot name="actions" />
    </div>
  </FullSizeContent>
</template>
