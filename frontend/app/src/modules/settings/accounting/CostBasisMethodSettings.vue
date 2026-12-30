<script setup lang="ts">
import type { ForwardedProps } from '@/modules/core/common/forwarded-props';
import { RuiMenuSelect } from '@rotki/ui-library';
import { useCostBasisMethod } from '@/modules/settings/accounting/use-cost-basis-method';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import ListItem from '@/modules/shell/components/ListItem.vue';

interface Props {
  label: string;
  franceRequirement: string;
  successMessages: string[];
  errorMessages: string[];
}

defineOptions({
  inheritAttrs: false,
});

const modelValue = defineModel<CostBasisMethod>({ required: true });

defineProps<Props & /* @vue-ignore */ ForwardedProps<typeof RuiMenuSelect, Props>>();

const { costBasisMethodData, formatMethod } = useCostBasisMethod();
</script>

<template>
  <RuiMenuSelect
    v-bind="$attrs"
    v-model="modelValue"
    :label="label"
    :success-messages="successMessages"
    :error-messages="errorMessages"
    :options="costBasisMethodData"
    data-testid="cost-basis-method-select"
    key-attr="identifier"
  >
    <template #selection="{ item }">
      <span class="font-medium">{{ item.identifier === CostBasisMethod.UK ? item.label : formatMethod(item.identifier) }}</span>
    </template>
    <template #item="{ item }">
      <ListItem
        no-padding
        no-hover
        :title="formatMethod(item.identifier)"
        :subtitle="item.identifier === CostBasisMethod.FRANCE && franceRequirement ? franceRequirement : item.label"
      />
    </template>
  </RuiMenuSelect>
</template>
