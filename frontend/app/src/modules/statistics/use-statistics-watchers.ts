import { get } from '@vueuse/shared';
import { storeToRefs } from 'pinia';
import { watch } from 'vue';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { usePremium } from '@/modules/premium/use-premium';
import { useSessionMetadataStore } from '@/modules/session/use-session-metadata-store';
import { useSnapshotRates } from '@/modules/statistics/pricing/use-snapshot-rates';
import { useStatisticsDataFetching } from '@/modules/statistics/use-statistics-data-fetching';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

export function useStatisticsWatchers(): void {
  const premium = usePremium();
  const { logged } = storeToRefs(useSessionAuthStore());
  const { lastBalanceSave } = storeToRefs(useSessionMetadataStore());
  const { netValue } = storeToRefs(useStatisticsStore());
  const { fetchNetValue } = useStatisticsDataFetching();

  useSnapshotRates();

  watch(premium, async () => {
    if (get(logged))
      await fetchNetValue();
  });

  // The backend saves scheduled snapshots on its own, so a new save time is the only sign of one.
  watch(lastBalanceSave, async (timestamp) => {
    if (get(logged) && timestamp > 0 && !get(netValue).times.includes(timestamp))
      await fetchNetValue();
  });
}
