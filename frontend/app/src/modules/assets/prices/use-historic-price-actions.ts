import { useAssetPricesApi } from '@/modules/assets/api/use-asset-prices-api';
import { usePriceSeriesStore } from '@/modules/statistics/pricing/use-price-series-store';

type HistoricPriceActions = Pick<
  ReturnType<typeof useAssetPricesApi>,
  'addHistoricalPrice' | 'deleteHistoricalPrice' | 'editHistoricalPrice' | 'fetchHistoricalPrices' | 'fetchOraclePrices'
>;

/** All editors invalidate the same UTC day, including quotes derived from the changed pair. */
export function useHistoricPriceActions(): HistoricPriceActions {
  const api = useAssetPricesApi();
  const { invalidateDaily } = usePriceSeriesStore();

  async function write(timestamp: number, result: Promise<boolean>): Promise<boolean> {
    const saved = await result;
    if (saved)
      invalidateDaily(timestamp);
    return saved;
  }

  return {
    addHistoricalPrice: async payload => write(payload.timestamp, api.addHistoricalPrice(payload)),
    deleteHistoricalPrice: async payload => write(payload.timestamp, api.deleteHistoricalPrice(payload)),
    editHistoricalPrice: async payload => write(payload.timestamp, api.editHistoricalPrice(payload)),
    fetchHistoricalPrices: api.fetchHistoricalPrices,
    fetchOraclePrices: api.fetchOraclePrices,
  };
}
