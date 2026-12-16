import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { watch } from 'vue';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { usePremium } from '@/modules/premium/use-premium';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useSnapshotRates } from '@/modules/statistics/pricing/use-snapshot-rates';
import { useStatisticsDataFetching } from '@/modules/statistics/use-statistics-data-fetching';

export function useStatisticsWatchers(): void {
  const premium = usePremium();
  const { logged } = storeToRefs(useSessionAuthStore());
  const { lastBalanceSave } = storeToRefs(useSessionMetadataStore());
  const { fetchNetValue } = useStatisticsDataFetching();

  useSnapshotRates();

  watch(premium, async () => {
    if (get(logged))
      await fetchNetValue();
  });

  watch(lastBalanceSave, async (current, previous) => {
    if (get(logged) && previous > 0 && current > previous)
      await fetchNetValue();
  });
}
