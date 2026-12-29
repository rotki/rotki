<script setup lang="ts">
import type { ForwardedProps } from '@/modules/core/common/forwarded-props';
import type { WritableSettingKeyOf } from '@/modules/settings/settings-writer';
import { RuiCheckbox, RuiSwitch } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { computed } from 'vue';

import { useSettingModel } from '@/modules/settings/use-setting-model';
import { resolveSettingMessage, useSettingWriteFeedback } from '@/modules/settings/use-setting-write-feedback';

interface Props {
  setting: WritableSettingKeyOf<boolean | null | undefined>;
  label?: string;
  /** Show and write the negation of the stored value. */
  inverted?: boolean;
  control?: 'switch' | 'checkbox';
  /** Static text, or a callback given the displayed value (e.g. distinct enabled/disabled copy). */
  successMessage?: string | ((value: boolean) => string);
  errorMessage?: string;
  debounce?: number;
}

/**
 * Generic owning component for a boolean setting. Given a registry key it manages its own local draft
 * and persistence through `useSettingModel` (the writer pipeline), and surfaces the same "Settings
 * saved" / error messages the hand-written toggles did. Place it inside a `SettingsItem` for the
 * title/subtitle; this renders only the switch (or checkbox).
 *
 * `inverted` flips the displayed state against the stored value (e.g. an "animations note" toggle that
 * shows the opposite of `animationsEnabled`). Extra attributes (data-testid, size, class, hint) are
 * forwarded to the underlying control.
 */
defineOptions({ inheritAttrs: false });

const {
  setting,
  label = '',
  inverted = false,
  control = 'switch',
  successMessage = '',
  errorMessage = '',
  debounce = 0,
} = defineProps<Props & /* @vue-ignore */ ForwardedProps<typeof RuiSwitch, Props>>();

const emit = defineEmits<{
  /** Fired after a successful persist, mirroring the old `SettingsOption` `@finished` hook. */
  updated: [value: boolean];
}>();

const { error: writeError, model, pending, success: writeSuccess } = useSettingModel(setting, { debounce });

/**
 * The switch position, as the plain boolean the control needs.
 *
 * @remarks
 * A nullable-boolean setting reads `null` or `undefined` until the user has toggled it once, which
 * counts as off. `inverted` flips the read and the written value alike.
 */
const enabled = computed<boolean>({
  get: () => {
    const value = get(model) ?? false;
    return inverted ? !value : value;
  },
  set: (value) => {
    set(model, inverted ? !value : value);
  },
});

const { error, success } = useSettingWriteFeedback(
  { error: writeError, model, success: writeSuccess },
  () => resolveSettingMessage(successMessage, get(enabled)),
  { errorPrefix: () => errorMessage, onSaved: () => emit('updated', get(enabled)) },
);

defineExpose({ pending, saved: writeSuccess });
</script>

<template>
  <RuiCheckbox
    v-if="control === 'checkbox'"
    v-bind="$attrs"
    v-model="enabled"
    color="primary"
    :label="label"
    :success-messages="success"
    :error-messages="error"
  />
  <RuiSwitch
    v-else
    v-bind="$attrs"
    v-model="enabled"
    color="primary"
    :label="label"
    :success-messages="success"
    :error-messages="error"
  />
</template>
