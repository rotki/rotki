<script setup lang="ts">
import { computed, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { useRoute } from 'vue-router';
import { definePage } from 'vue-router/experimental';
import { msg } from '@/message-key';
import { NoteLocation } from '@/modules/core/common/notes';
import { ANNUAL_CLOSE_SETTINGS } from '@/modules/settings/accounting/annual-close';
import AnnualCloseSettingsCategory from '@/modules/settings/accounting/AnnualCloseSettingsCategory.vue';
import CostBasisSettingsCategory from '@/modules/settings/accounting/CostBasisSettingsCategory.vue';
import PnlCsvSettingsCategory from '@/modules/settings/accounting/PnlCsvSettingsCategory.vue';
import AccountingRuleSetting from '@/modules/settings/accounting/rule/AccountingRuleSetting.vue';
import TaxSettingsCategory from '@/modules/settings/accounting/TaxSettingsCategory.vue';
import SettingsPage from '@/modules/settings/controls/SettingsPage.vue';
import { SettingsCategoryIds, SettingsHighlightIds } from '@/modules/settings/setting-highlight-ids';
import { isAnnualCloseAvailable } from '@/modules/settings/settings-registry-accounting';
import { useSettingsHighlight } from '@/modules/settings/use-settings-highlight';

definePage({
  meta: {
    nav: { labelKey: msg.$t('navigation_menu.settings_sub.accounting'), icon: 'lu-file-spreadsheet', parent: '/settings' },
    canNavigateBack: true,
    noteLocation: NoteLocation.SETTINGS_ACCOUNTING,
  },
});

const { t } = useI18n({ useScope: 'global' });
const showAnnualClose = isAnnualCloseAvailable();

const route = useRoute();
const { requestHighlight } = useSettingsHighlight();

const navigation = computed<{ id: string; label: string }[]>(() => [
  { id: SettingsCategoryIds.ACCOUNTING_RULES, label: t('accounting_settings.rule.title') },
  { id: SettingsCategoryIds.COST_BASIS, label: t('accounting_settings.cost_basis.title') },
  { id: SettingsCategoryIds.TAXES, label: t('accounting_settings.taxes.title') },
  { id: SettingsCategoryIds.PNL_CSV, label: t('account_settings.csv_export_settings.title') },
  ...(showAnnualClose ? [{ id: SettingsCategoryIds.ANNUAL_CLOSE, label: t('history.annual_close.title') }] : []),
]);

/** The rules table above the destination reaches its initial height after its first fetch. */
function highlightLinkedSetting(): void {
  if (showAnnualClose && route.hash === ANNUAL_CLOSE_SETTINGS.hash)
    requestHighlight(SettingsCategoryIds.ANNUAL_CLOSE, SettingsHighlightIds.ANNUAL_CLOSE);
  else if (route.hash === `#${SettingsHighlightIds.WALLET_BASED_COST_TRACKING}`)
    requestHighlight(SettingsCategoryIds.COST_BASIS, SettingsHighlightIds.WALLET_BASED_COST_TRACKING);
}

watch(() => route.hash, highlightLinkedSetting);
</script>

<template>
  <SettingsPage :navigation="navigation">
    <div :id="SettingsCategoryIds.ACCOUNTING_RULES">
      <AccountingRuleSetting @ready="highlightLinkedSetting()" />
    </div>
    <CostBasisSettingsCategory :id="SettingsCategoryIds.COST_BASIS" />
    <TaxSettingsCategory :id="SettingsCategoryIds.TAXES" />
    <PnlCsvSettingsCategory :id="SettingsCategoryIds.PNL_CSV" />
    <AnnualCloseSettingsCategory
      v-if="showAnnualClose"
      :id="SettingsCategoryIds.ANNUAL_CLOSE"
    />
  </SettingsPage>
</template>
