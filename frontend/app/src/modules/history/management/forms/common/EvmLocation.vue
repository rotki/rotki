<script setup lang="ts">
import { RuiTextField } from '@rotki/ui-library';
import { useI18n } from 'vue-i18n';
import EventLocationLabel from '@/modules/history/management/forms/common/EventLocationLabel.vue';

const locationLabel = defineModel<string>('locationLabel', { required: true });
const address = defineModel<string>('address', { required: true });

defineProps<{
  location: string;
  transfer: boolean;
  errorMessages: {
    address: string[];
    locationLabel: string[];
  };
}>();

const emit = defineEmits<{
  blur: [source: 'address' | 'locationLabel'];
}>();

const { t } = useI18n({ useScope: 'global' });
</script>

<template>
  <div class="grid md:grid-cols-2 gap-4">
    <EventLocationLabel
      v-model="locationLabel"
      :is-sender="transfer"
      :required="transfer"
      :location="location"
      :error-messages="errorMessages.locationLabel"
      @blur="emit('blur', 'locationLabel')"
    />

    <RuiTextField
      v-model="address"
      clearable
      data-testid="address"
      :required="transfer"
      :label="transfer ? t('transactions.events.form.transfer.recipient') : t('transactions.events.form.contract_address.label')"
      :error-messages="errorMessages.address"
      @blur="emit('blur', 'address')"
    />
  </div>
</template>
