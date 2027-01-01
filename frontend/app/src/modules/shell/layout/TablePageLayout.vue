<script setup lang="ts">
import { RuiIcon } from '@rotki/ui-library';
import { computed, type HTMLAttributes } from 'vue';

interface Props {
  hideHeader?: boolean;
  child?: boolean;
  title?: string[];
  /** Fit beneath the app bar and shell padding when the table scrolls internally. */
  fillsHeight?: boolean;
}

const { hideHeader, child, title, fillsHeight } = defineProps<Props & /* @vue-ignore */ Omit<HTMLAttributes, keyof Props>>();

defineSlots<{
  default?: () => unknown;
  title?: () => unknown;
  buttons?: () => unknown;
  tabs?: () => unknown;
}>();

const lastTitleIndex = computed<number>(() => (title?.length ?? 0) - 1);
</script>

<template>
  <div :class="{ container: !child }">
    <div
      class="flex flex-col gap-4"
      :class="{ 'min-h-[calc(100dvh-5.5rem)] md:min-h-[calc(100dvh-6rem)]': fillsHeight }"
    >
      <div
        v-if="!hideHeader"
        class="flex flex-wrap items-center gap-2 lg:gap-4 min-h-9"
      >
        <div
          v-if="title || $slots.title"
          class="text-sm text-rui-text flex items-center font-medium"
        >
          <slot name="title">
            <template
              v-for="(item, index) in title"
              :key="index"
            >
              <span
                v-if="index < lastTitleIndex"
                class="text-rui-text-secondary flex items-center"
              >
                {{ item }}
                <RuiIcon
                  name="lu-chevron-right"
                  size="16"
                  class="mx-2"
                />
              </span>
              <span
                v-else
                class="text-rui-text"
              >
                {{ item }}
              </span>
            </template>
          </slot>
        </div>
        <div class="hidden sm:block sm:grow" />
        <slot name="buttons" />
      </div>
      <slot name="tabs" />
      <div
        class="flex flex-col gap-4"
        :class="{ 'flex-1': fillsHeight }"
      >
        <slot />
      </div>
    </div>
  </div>
</template>
