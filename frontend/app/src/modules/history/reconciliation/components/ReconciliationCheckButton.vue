<script setup lang="ts">
import { RuiButton, RuiIcon, RuiTooltip } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';

const { detecting = false, disabled = false, disabledReason, label } = defineProps<{
  detecting?: boolean;
  disabled?: boolean;
  disabledReason?: string;
  label?: string;
}>();

const emit = defineEmits<{
  check: [];
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <RuiTooltip
    :disabled="!disabledReason"
    :open-delay="300"
  >
    <template #activator>
      <span>
        <RuiButton
          color="primary"
          :loading="detecting"
          :disabled="disabled"
          data-testid="reconciliation-check-now"
          @click="emit('check')"
        >
          <template #prepend>
            <RuiIcon name="lu-scale" />
          </template>
          {{ label ?? t('data_issues.reconciliation.check.action') }}
        </RuiButton>
      </span>
    </template>
    {{ disabledReason }}
  </RuiTooltip>
</template>
