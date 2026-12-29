<script setup lang="ts">
import type { Row } from '../use-annual-table';
import { useI18n } from 'vue-i18n';

const { row } = defineProps<{ row: Row }>();
const { t } = useI18n({ useScope: 'global' });
const endpoints = ['source', 'destination'] as const;
</script>

<template>
  <div class="flex min-w-32 max-w-56 flex-col gap-2 whitespace-normal wrap-anywhere">
    <template v-if="row.source || row.destination">
      <template
        v-for="side in endpoints"
        :key="side"
      >
        <div
          v-if="row[side]"
          class="flex flex-col"
          :data-testid="`annual-journal-${side}`"
        >
          <span>
            <span class="font-medium">{{ side === 'source' ? t('history.annual_close.from') : t('history.annual_close.to') }}</span>
            {{ row[side].location ?? row.location }}
          </span>
          <span v-if="row[side].protocol">{{ row[side].protocol }}</span>
          <span v-if="row[side].asset && row.source && row.destination">{{ row[side].asset }}</span>
          <span class="text-caption whitespace-pre-wrap text-rui-text-secondary">
            {{ row[side].locationLabel === undefined ? row.address : row[side].locationLabel }}
          </span>
        </div>
      </template>
    </template>
    <div
      v-else
      class="flex flex-col gap-1"
    >
      <span>{{ row.location }}</span>
      <span v-if="row.protocol">{{ row.protocol }}</span>
      <span class="text-caption whitespace-pre-wrap text-rui-text-secondary">{{ row.address }}</span>
    </div>
  </div>
</template>
