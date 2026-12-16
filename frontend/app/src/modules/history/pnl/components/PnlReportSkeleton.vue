<script setup lang="ts">
import { RuiSkeletonLoader } from '@rotki/ui-library';
import { set, useTimeoutFn } from '@vueuse/shared';
import { shallowRef } from 'vue';
import { useI18n } from 'vue-i18n';

/**
 * Stands in for the report while its first load runs, in the shape of the report. It takes its
 * space at once but only shows after a moment, since most periods load before it would be read.
 */
const APPEAR_DELAY_MS = 250;

const KPI_CARDS = 4;
const TABLE_ROWS = 5;

const { t } = useI18n({ useScope: 'global' });

const visible = shallowRef<boolean>(false);

useTimeoutFn(() => {
  set(visible, true);
}, APPEAR_DELAY_MS);
</script>

<template>
  <div
    class="flex flex-col gap-4"
    :class="{ invisible: !visible }"
    role="status"
    aria-busy="true"
    :aria-label="t('history.pnl.loading')"
  >
    <div class="grid grid-cols-2 xl:grid-cols-4 gap-3 sm:gap-4">
      <div
        v-for="card in KPI_CARDS"
        :key="card"
        class="flex flex-col gap-3 rounded-rui-card border border-rui-divider bg-rui-surface p-3 sm:p-4"
      >
        <RuiSkeletonLoader class="h-4 w-24" />
        <RuiSkeletonLoader class="h-7 w-36 max-w-full" />
        <RuiSkeletonLoader class="h-4 w-full" />
      </div>
    </div>
    <div class="grid grid-cols-1 lg:grid-cols-3 gap-4">
      <div class="flex flex-col gap-4 lg:col-span-2 rounded-rui-card border border-rui-divider bg-rui-surface p-4">
        <RuiSkeletonLoader class="h-6 w-40" />
        <RuiSkeletonLoader class="h-44 w-full" />
      </div>
      <div class="flex flex-col gap-4 rounded-rui-card border border-rui-divider bg-rui-surface p-4">
        <RuiSkeletonLoader class="h-6 w-28" />
        <RuiSkeletonLoader class="h-5 w-full" />
        <RuiSkeletonLoader class="h-5 w-full" />
        <RuiSkeletonLoader class="h-5 w-full" />
      </div>
    </div>
    <div class="flex flex-col gap-4 rounded-rui-card border border-rui-divider bg-rui-surface p-4">
      <RuiSkeletonLoader class="h-6 w-32" />
      <RuiSkeletonLoader
        v-for="row in TABLE_ROWS"
        :key="row"
        class="h-8 w-full"
      />
    </div>
  </div>
</template>
