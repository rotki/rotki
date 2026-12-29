<script setup lang="ts">
import { RuiButton } from '@rotki/ui-library';
import { until } from '@vueuse/core';
import { get } from '@vueuse/shared';
import { type HTMLAttributes, useTemplateRef } from 'vue';
import { useI18n } from 'vue-i18n';
import { onBeforeRouteLeave } from 'vue-router';
import { ANNUAL_CLOSE_SETTINGS } from '@/modules/settings/accounting/annual-close';
import SettingsItem from '@/modules/settings/controls/SettingsItem.vue';
import SettingSwitch from '@/modules/settings/controls/SettingSwitch.vue';
import { SettingsCategoryIds, SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import SettingCategory from '@/modules/settings/SettingCategory.vue';
import { useSetting } from '@/modules/settings/use-setting';
import { useSettingsHighlight } from '@/modules/settings/use-settings-highlight';

defineProps<
  /* @vue-ignore */ HTMLAttributes
>();

const { t } = useI18n({ useScope: 'global' });
const toggle = useTemplateRef<InstanceType<typeof SettingSwitch>>('toggle');
const enabled = useSetting('annualCloseEnabled');
const { requestHighlight } = useSettingsHighlight();

onBeforeRouteLeave(async (to, from) => {
  const control = get(toggle);
  if (control?.pending) {
    await until(() => control.pending).toBe(false);
    if (!control.saved)
      return false;
  }

  // A repeated search redirects to the current hash, so the page's hash watcher won't fire.
  if (to.name === '/history/pnl/annual' && from.hash === ANNUAL_CLOSE_SETTINGS.hash && !get(enabled))
    requestHighlight(SettingsCategoryIds.ANNUAL_CLOSE, SettingsHighlightIds.ANNUAL_CLOSE);
  return true;
});
</script>

<template>
  <SettingCategory>
    <template #title>
      {{ t('history.annual_close.title') }}
    </template>
    <template #subtitle>
      {{ t('accounting_settings.annual_close.description') }}
    </template>
    <SettingsItem setting-key="annualCloseEnabled">
      <template #subtitle>
        {{ t('accounting_settings.annual_close.hint') }}
      </template>
      <SettingSwitch
        ref="toggle"
        setting="annualCloseEnabled"
        data-testid="annual-close-switch"
        :disabled="toggle?.pending"
        :label="t('accounting_settings.annual_close.enable')"
      />
      <div
        v-if="toggle?.pending"
        role="status"
        class="text-sm text-rui-text-secondary"
      >
        {{ t('accounting_settings.annual_close.saving') }}
      </div>
      <RouterLink
        v-else-if="enabled"
        #default="{ href, navigate }"
        :to="{ name: '/history/pnl/annual' }"
        custom
      >
        <RuiButton
          tag="a"
          :href="href"
          color="primary"
          variant="outlined"
          class="w-fit mt-2 mb-3"
          data-testid="annual-close-open"
          @click="navigate($event)"
        >
          {{ t('accounting_settings.annual_close.open') }}
        </RuiButton>
      </RouterLink>
    </SettingsItem>
  </SettingCategory>
</template>
