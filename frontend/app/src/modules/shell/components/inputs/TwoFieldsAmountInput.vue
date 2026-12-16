<script lang="ts" setup>
import { RuiButton, RuiButtonGroup, RuiProgress } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed, nextTick, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { arrayify } from '@/modules/core/common/data/array';
import { useScramble } from '@/modules/settings/use-scramble';
import AmountInput from '@/modules/shell/components/inputs/AmountInput.vue';

defineOptions({
  inheritAttrs: false,
});

const primaryValue = defineModel<string>('primaryValue', { required: true });
const secondaryValue = defineModel<string>('secondaryValue', { required: true });
const reversed = defineModel<boolean>('reversed', { default: false });

const {
  disabled = false,
  errorMessages = {},
  label = {},
  loading = false,
  sensitive = false,
} = defineProps<{
  label?: { primary?: string; secondary?: string };
  errorMessages?: {
    primary?: string | string[];
    secondary?: string | string[];
  };
  loading?: boolean;
  disabled?: boolean;
  /** Marks the value as a personal amount, blurred until focused while scramble or a privacy mode is on. The price never is. */
  sensitive?: boolean;
}>();

const { t } = useI18n({ useScope: 'global' });

const { scrambleData } = useScramble();

const input = useTemplateRef<InstanceType<typeof AmountInput>>('input');

const entered = computed<string>({
  get: () => (get(reversed) ? get(secondaryValue) : get(primaryValue)),
  set: (value: string) => {
    if (get(reversed))
      set(secondaryValue, value);
    else
      set(primaryValue, value);
  },
});

const derived = computed<string>(() => (get(reversed) ? get(primaryValue) : get(secondaryValue)));

const derivedLabel = computed<string | undefined>(() => (get(reversed) ? label.primary : label.secondary));

const derivedHint = computed<string | undefined>(() => (get(derived) ? `${get(derivedLabel)}: ${get(derived)}` : undefined));

const blurHint = computed<boolean>(() => sensitive && !get(reversed) && get(scrambleData) && !!get(derived));

const enteredLabel = computed<string | undefined>(() => (get(reversed) ? label.secondary : label.primary));

const aggregatedErrorMessages = computed<string[]>(() => {
  const primary = errorMessages?.primary || [];
  const secondary = errorMessages?.secondary || [];

  return [...arrayify(primary), ...arrayify(secondary)];
});

type EnteredFigure = 'price' | 'value';

/**
 * The toggle's own values are strings: a bare `model-value` attribute on a button reaches its
 * generic prop as an empty string rather than `true`, which left the Value button doing nothing.
 */
const enteredFigure = computed<EnteredFigure>(() => (get(reversed) ? 'value' : 'price'));

/**
 * Switches between entering the price and entering the value, then focuses the field.
 *
 * @param figure - which figure is entered; a required group only ever emits a single value
 */
function choose(figure: EnteredFigure | EnteredFigure[] | undefined): void {
  if (figure !== 'price' && figure !== 'value')
    return;
  set(reversed, figure === 'value');
  nextTick(() => get(input)?.focus());
}
</script>

<template>
  <div v-bind="$attrs">
    <div class="mb-1 text-sm font-medium text-rui-text">
      {{ enteredLabel }}
    </div>
    <div class="flex items-start gap-2">
      <AmountInput
        ref="input"
        v-model="entered"
        class="group/amount min-w-0 flex-1"
        :label="enteredLabel"
        label-placement="hidden"
        :disabled="disabled"
        :error-messages="aggregatedErrorMessages"
        :hint="derivedHint"
        :sensitive="sensitive && reversed"
        :data-testid="reversed ? 'secondary' : 'primary'"
      >
        <template
          v-if="blurHint"
          #hint
        >
          {{ derivedLabel }}:
          <span
            class="inline-block blur group-focus-within/amount:blur-none"
            data-testid="blurred-hint"
          >
            {{ derived }}
          </span>
        </template>
        <template
          v-if="loading"
          #append
        >
          <RuiProgress
            circular
            variant="indeterminate"
            size="16"
            thickness="2"
            color="primary"
          />
        </template>
      </AmountInput>
      <RuiButtonGroup
        :model-value="enteredFigure"
        variant="segmented"
        class="shrink-0"
        required
        :disabled="disabled"
        data-testid="grouped-amount-input-swap"
        @update:model-value="choose($event)"
      >
        <RuiButton model-value="price">
          {{ t('common.price') }}
        </RuiButton>
        <RuiButton model-value="value">
          {{ t('common.value') }}
        </RuiButton>
      </RuiButtonGroup>
    </div>
  </div>
</template>
