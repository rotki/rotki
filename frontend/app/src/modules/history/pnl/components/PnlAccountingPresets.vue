<script setup lang="ts">
import { RuiButton, RuiCheckbox, RuiIcon, RuiMenu } from '@rotki/ui-library';
import { get, set } from '@vueuse/shared';
import { shallowRef, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useCurrencies } from '@/modules/assets/amount-display/currencies';
import { PNL_PRESETS, type PnlPreset, presetSettings } from '@/modules/history/pnl/pnl-presets';
import { useAccountingSettings } from '@/modules/settings/accounting/use-accounting-settings';
import { useSettingsWriter } from '@/modules/settings/settings-writer';
import { useSetting } from '@/modules/settings/use-setting';
import FailureStrip from '@/modules/shell/components/FailureStrip.vue';
import { useFailureSlot } from '@/modules/shell/components/named-failure';

const { processing } = defineProps<{ processing: boolean }>();

const emit = defineEmits<{
  applied: [];
}>();

const { t } = useI18n({ useScope: 'global' });

const open = shallowRef<boolean>(false);
const selected = shallowRef<PnlPreset>();
const reset = shallowRef<boolean>(false);
const saving = shallowRef<boolean>(false);

const currency = useSetting('currencySymbol');
const { findCurrency } = useCurrencies();
const { writeMany } = useSettingsWriter();
const { resetToDefaults } = useAccountingSettings();
const { clear, failure, report } = useFailureSlot();

function select(preset: PnlPreset): void {
  set(selected, preset);
  set(reset, false);
  clear();
}

async function resetRules(): Promise<boolean> {
  const outcome = await resetToDefaults();
  if (outcome?.success)
    return true;

  report(t('history.pnl.presets.reset_failed'), outcome?.message || t('history.pnl.presets.check_task'));
  return false;
}

async function apply(): Promise<void> {
  const preset = get(selected);
  if (!preset || get(saving) || processing)
    return;

  const resetAll = get(reset);
  set(saving, true);
  clear();
  let saved = false;
  try {
    const result = await writeMany({
      ...presetSettings(preset, resetAll),
      currency: findCurrency(preset.currency),
    });
    if (!result.success) {
      report(t('history.pnl.presets.save_failed'), result.message);
      return;
    }
    saved = true;

    if (resetAll && !await resetRules())
      return;

    set(open, false);
  }
  catch (error: unknown) {
    report(saved ? t('history.pnl.presets.reset_failed') : t('history.pnl.presets.save_failed'), error);
  }
  finally {
    set(saving, false);
    if (saved)
      emit('applied');
  }
}

watch(open, (visible) => {
  if (visible) {
    set(selected, undefined);
    set(reset, false);
    clear();
  }
});
</script>

<template>
  <RuiMenu
    v-model="open"
    lazy
    role="dialog"
    :menu-label="t('history.pnl.presets.title')"
    :persistent="saving"
    :persist-on-activator-click="saving"
    :close-on-content-click="false"
    :class-names="{ menu: 'w-120 max-w-[calc(100vw-2rem)]' }"
    :options="{ placement: 'bottom-end' }"
  >
    <template #activator="{ attrs }">
      <RuiButton
        v-bind="attrs"
        variant="outlined"
        data-testid="pnl-presets-button"
      >
        <template #prepend>
          <RuiIcon name="lu-globe" />
        </template>
        {{ t('history.pnl.presets.title') }}
      </RuiButton>
    </template>

    <div
      class="flex max-h-[75dvh] flex-col gap-4 p-4 text-sm text-rui-text"
      :aria-busy="saving"
      data-testid="pnl-presets-panel"
    >
      <div class="flex min-h-0 flex-col gap-3 overflow-y-auto">
        <h2 class="font-medium">
          {{ t('history.pnl.presets.choose') }}
        </h2>
        <div class="flex flex-wrap gap-2">
          <RuiButton
            v-for="preset in PNL_PRESETS"
            :key="preset.country"
            class="grow basis-32"
            :variant="selected === preset ? 'default' : 'outlined'"
            :color="selected === preset ? 'primary' : undefined"
            :aria-pressed="selected === preset"
            :disabled="saving"
            :data-testid="`pnl-preset-${preset.country}`"
            @click="select(preset)"
          >
            <template
              v-if="selected === preset"
              #prepend
            >
              <RuiIcon name="lu-check" />
            </template>
            {{ t(preset.name) }}
          </RuiButton>
        </div>
        <div
          v-if="selected"
          class="flex flex-col gap-1"
          aria-live="polite"
          data-testid="pnl-preset-preview"
        >
          <p class="font-medium">
            {{ currency === selected.currency
              ? t('history.pnl.presets.currency_unchanged', { currency })
              : t('history.pnl.presets.currency', { current: currency, next: selected.currency }) }}
          </p>
          <p>{{ t(selected.description) }}</p>
        </div>
        <p class="text-rui-text-secondary">
          {{ t('history.pnl.presets.scope') }}
        </p>
        <div class="border-t border-rui-divider pt-2">
          <RuiCheckbox
            v-model="reset"
            details="hidden"
            color="error"
            :disabled="saving || !selected"
            data-testid="pnl-preset-reset"
          >
            {{ t('history.pnl.presets.reset') }}
          </RuiCheckbox>
          <p
            v-if="reset"
            role="alert"
            class="font-medium"
          >
            {{ t('history.pnl.presets.warning') }}
          </p>
        </div>
        <p
          class="rounded-md bg-rui-grey-50 p-3 text-xs dark:bg-rui-grey-900"
          data-testid="pnl-preset-disclaimer"
        >
          {{ t('history.pnl.presets.disclaimer') }}
        </p>
      </div>
      <FailureStrip
        v-if="failure"
        :title="failure.title"
        :failure="failure.failure"
        class="max-h-28 shrink-0 overflow-y-auto wrap-anywhere"
      />
      <div class="flex shrink-0 items-center justify-end gap-2">
        <span
          v-if="processing"
          class="mr-auto text-xs text-rui-text-secondary"
        >
          {{ t('history.pnl.health.process_running_title') }}
        </span>
        <RuiButton
          variant="text"
          :disabled="saving"
          data-testid="pnl-preset-cancel"
          @click="open = false"
        >
          {{ t('common.actions.cancel') }}
        </RuiButton>
        <RuiButton
          :color="reset ? 'error' : 'primary'"
          :loading="saving"
          :disabled="!selected || saving || processing"
          data-testid="pnl-preset-apply"
          @click="apply()"
        >
          {{ reset ? t('history.pnl.presets.reset_apply') : t('history.pnl.presets.apply') }}
        </RuiButton>
      </div>
    </div>
  </RuiMenu>
</template>
