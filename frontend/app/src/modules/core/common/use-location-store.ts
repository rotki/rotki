import type { AllLocation, ExchangeRegion, TradeLocationData } from '@/modules/core/common/location';
import { toSentenceCase } from '@rotki/common';
import { getPublicProtocolImagePath } from '@/modules/core/common/file/file';

export const useLocationStore = defineStore('locations', () => {
  const allLocations = ref<AllLocation>({});

  // eslint-disable-next-line @typescript-eslint/unbound-method
  const { t, te } = useI18n({ useScope: 'global' });

  const toTradeLocationData = (locations: AllLocation): TradeLocationData[] =>
    Object.entries(locations).map(([identifier, item]) => {
      let name: string;

      if (item.label) {
        name = item.label;
      }
      else {
        const translationKey = `backend_mappings.trade_location.${identifier}`;
        if (te(translationKey))
          name = t(translationKey);
        else name = toSentenceCase(identifier);
      }

      const mapped = {
        identifier,
        ...item,
        name,
      };

      if (item.image)
        mapped.image = getPublicProtocolImagePath(item.image);

      return mapped;
    });

  const tradeLocations = computed(() => toTradeLocationData(get(allLocations)));

  const allExchanges = computed<string[]>(() => {
    const locations = get(allLocations);
    return Object.keys(locations).filter((key) => {
      const location = locations[key];
      return location.isExchange ?? location.exchangeDetails;
    });
  });

  const exchangesWithKey = computed<string[]>(() => {
    const locations = get(allLocations);
    return get(allExchanges).filter(key => locations[key].exchangeDetails?.isExchangeWithKey);
  });

  const exchangesWithPassphrase = computed<string[]>(() => {
    const locations = get(allLocations);
    return get(exchangesWithKey).filter(key => locations[key].exchangeDetails?.isExchangeWithPassphrase);
  });

  const exchangesWithoutApiSecret = computed<string[]>(() => {
    const locations = get(allLocations);
    return get(exchangesWithKey).filter(key => locations[key].exchangeDetails?.isExchangeWithoutApiSecret);
  });

  const experimentalExchanges = computed<string[]>(() => {
    const locations = get(allLocations);
    return get(exchangesWithKey).filter(key => locations[key].exchangeDetails?.experimental);
  });

  /** The regions of each exchange that has more than one regional entity, the default one first. */
  const exchangeRegions = computed<ReadonlyMap<string, readonly ExchangeRegion[]>>(() => {
    const locations = get(allLocations);
    return new Map(get(exchangesWithKey).flatMap((key): [string, ExchangeRegion[]][] => {
      const regions = locations[key].exchangeDetails?.regions;
      return regions ? [[key, regions]] : [];
    }));
  });

  function useIsExperimentalExchange(location: MaybeRefOrGetter<string>): ComputedRef<boolean> {
    return computed(() => get(experimentalExchanges).includes(toValue(location)));
  }

  return {
    allExchanges,
    allLocations,
    exchangeRegions,
    exchangesWithKey,
    exchangesWithoutApiSecret,
    exchangesWithPassphrase,
    experimentalExchanges,
    tradeLocations,
    useIsExperimentalExchange,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useLocationStore, import.meta.hot));
