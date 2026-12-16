<script setup lang="ts">
import { RuiChip, RuiTooltip } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';

/** Marks a figure that covers only the events processed so far. */
const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <RuiTooltip :open-delay="200">
    <template #activator>
      <RuiChip
        size="xs"
        color="warning"
        variant="tonal"
        data-testid="pnl-partial-chip"
      >
        {{ t('history.pnl.kpi.partial') }}
      </RuiChip>
    </template>
    {{ t('history.pnl.kpi.partial_hint') }}
  </RuiTooltip>
</template>
