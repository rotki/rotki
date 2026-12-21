<script setup lang="ts">
import type { ManualPriceFormPayload } from '@/modules/assets/prices/price-types';
import { startPromise } from '@shared/utils';
import { isDefined, watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { isErr } from 'plainfp/result';
import { computed, ref, shallowRef, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { isEvmNft, isNft } from '@/modules/assets/nft-utils';
import LatestPriceForm from '@/modules/assets/prices/latest/LatestPriceForm.vue';
import { useLatestPrices } from '@/modules/assets/prices/use-latest-price-manager';
import { useNftTokenValues } from '@/modules/balances/nft/use-nft-token-values';
import BigDialog from '@/modules/shell/components/dialogs/BigDialog.vue';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';

const open = defineModel<boolean>('open', { required: true });

const {
  disableFromAsset = false,
  editableItem = null,
  editMode,
  prefill = null,
} = defineProps<{
  editableItem?: ManualPriceFormPayload | null;
  editMode?: boolean;
  disableFromAsset?: boolean;
  prefill?: ManualPriceFormPayload | null;
}>();

const emit = defineEmits<{
  refresh: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const modelValue = ref<ManualPriceFormPayload>();
const loading = ref(false);
/** Why the last save failed; the form keeps what was typed, and Save is the retry. */
const saveError = shallowRef<unknown>();
const form = useTemplateRef<InstanceType<typeof LatestPriceForm>>('form');
const stateUpdated = ref(false);

const emptyPrice: () => ManualPriceFormPayload = () => ({
  fromAsset: '',
  price: '',
  toAsset: '',
});

const { save: saveAction } = useLatestPrices();
const { refreshNftTokenValues } = useNftTokenValues();

async function save() {
  if (!isDefined(modelValue))
    return false;

  const formRef = get(form);
  const valid = formRef?.validate();
  if (!valid)
    return false;

  set(loading, true);
  set(saveError, undefined);
  const price = get(modelValue);
  const outcome = await saveAction(price);
  set(loading, false);

  if (isErr(outcome)) {
    set(saveError, outcome.error);
    return false;
  }
  if (outcome.value) {
    if (isNft(price.fromAsset) || isEvmNft(price.fromAsset))
      startPromise(refreshNftTokenValues());
    set(modelValue, undefined);
    emit('refresh');
  }
  return outcome.value;
}

const saveErrorTitle = computed<string>(() =>
  (editMode ?? !!editableItem)
    ? t('price_management.edit.error.title')
    : t('price_management.add.error.title'),
);

const dialogTitle = computed<string>(() =>
  editableItem
    ? t('price_management.dialog.edit_title')
    : t('price_management.dialog.add_title'),
);

watchImmediate([open, () => editableItem, () => prefill], ([open, editableItemVal, prefillVal]) => {
  set(saveError, undefined);
  if (!open) {
    set(modelValue, undefined);
  }
  else {
    if (editableItemVal) {
      set(modelValue, editableItemVal);
    }
    else if (prefillVal) {
      set(modelValue, { ...prefillVal });
    }
    else {
      set(modelValue, emptyPrice());
    }
  }
});
</script>

<template>
  <BigDialog
    :display="!!modelValue"
    :title="dialogTitle"
    :action="{ primary: t('common.actions.save') }"
    :layout="{ autoHeight: true, divide: true, maxWidth: '640px' }"
    :loading="loading"
    :prompt-on-close="stateUpdated"
    @confirm="save()"
    @cancel="open = false"
  >
    <FailureStrip
      v-if="saveError"
      class="mb-4"
      :title="saveErrorTitle"
      :failure="saveError"
      data-testid="latest-price-save-error"
    />
    <LatestPriceForm
      v-if="modelValue"
      ref="form"
      v-model="modelValue"
      v-model:state-updated="stateUpdated"
      :edit-mode="editMode ?? !!editableItem"
      :disable-from-asset="disableFromAsset"
    />
  </BigDialog>
</template>
