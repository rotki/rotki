import { ValuationExclusionResponse } from '@/modules/assets/types';
import { api } from '@/modules/core/api/rotki-api';

interface UseAssetValuationExclusionApiReturn {
  getValuationExcludedAssets: () => Promise<string[]>;
  excludeFromValuation: (assets: string[]) => Promise<ValuationExclusionResponse>;
  includeInValuation: (assets: string[]) => Promise<ValuationExclusionResponse>;
}

/** The assets the user left out of current valuation: no current price, no current balance. */
export function useAssetValuationExclusionApi(): UseAssetValuationExclusionApiReturn {
  const getValuationExcludedAssets = async (): Promise<string[]> => api.get<string[]>('/assets/valuation_excluded');

  const excludeFromValuation = async (assets: string[]): Promise<ValuationExclusionResponse> =>
    ValuationExclusionResponse.parse(await api.put<ValuationExclusionResponse>('/assets/valuation_excluded', { assets }));

  const includeInValuation = async (assets: string[]): Promise<ValuationExclusionResponse> =>
    ValuationExclusionResponse.parse(await api.delete<ValuationExclusionResponse>('/assets/valuation_excluded', { body: { assets } }));

  return {
    excludeFromValuation,
    getValuationExcludedAssets,
    includeInValuation,
  };
}
