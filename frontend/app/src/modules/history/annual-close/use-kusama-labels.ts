import type { KusamaRecord } from './annual-imports';
import { computed, type ComputedRef } from 'vue';
import { useI18n } from 'vue-i18n';

export function useKusamaLabels(): ComputedRef<Record<KusamaRecord['kind'], string>> {
  const { t } = useI18n({ useScope: 'global' });
  return computed(() => ({
    fee: t('history.annual_close.external.fee'),
    grant: t('history.annual_close.treatment.grant'),
    receipt: t('history.annual_close.external.receipt'),
    reward: t('history.annual_close.external.reward'),
    send: t('history.annual_close.external.send'),
  }));
}
