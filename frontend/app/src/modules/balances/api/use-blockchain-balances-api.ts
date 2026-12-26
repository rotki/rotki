import type { Nullable } from '@rotki/common';
import type { PurgeableModule } from '@/modules/core/common/modules';
import { EvmTokensRecord } from '@/modules/balances/types/balances';
import { BlockchainBalances, type FetchBlockchainBalancePayload } from '@/modules/balances/types/blockchain-balances';
import { api } from '@/modules/core/api/rotki-api';
import { VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE } from '@/modules/core/api/utils';
import { type PendingTask, PendingTaskSchema } from '@/modules/core/tasks/types';

interface UseBlockchainBalancesApiReturn {
  queryBlockchainBalances: (payload: FetchBlockchainBalancePayload) => Promise<BlockchainBalances>;
  refreshBlockchainBalances: (payload: FetchBlockchainBalancePayload) => Promise<PendingTask>;
  queryXpubBalances: (payload: FetchBlockchainBalancePayload) => Promise<PendingTask>;
  fetchDetectedTokens: (chain: string, addresses: string[] | null) => Promise<EvmTokensRecord>;
  detectUniswapV3Positions: (chain: string, address: string) => Promise<PendingTask>;
  fetchDetectedTokensTask: (chain: string, addresses: string[]) => Promise<PendingTask>;
  deleteModuleData: (module?: Nullable<PurgeableModule>) => Promise<boolean>;
}

export function useBlockchainBalancesApi(): UseBlockchainBalancesApiReturn {
  const queryBlockchainBalances = async ({ addresses, blockchain }: FetchBlockchainBalancePayload): Promise<BlockchainBalances> => {
    let url = '/balances/blockchains';
    if (blockchain)
      url += `/${blockchain}`;

    const response = await api.get<BlockchainBalances>(url, {
      query: {
        addresses,
        onlyCache: true,
      },
      validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
    });
    return BlockchainBalances.parse(response);
  };

  const refreshBlockchainBalances = async ({ addresses, blockchain }: FetchBlockchainBalancePayload): Promise<PendingTask> => {
    let url = '/balances/blockchains';
    if (blockchain)
      url += `/${blockchain}`;

    const response = await api.post<PendingTask>(url, {
      addresses,
      asyncQuery: true,
    }, {
      validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
    });
    return PendingTaskSchema.parse(response);
  };

  const queryXpubBalances = async ({ addresses, blockchain }: FetchBlockchainBalancePayload): Promise<PendingTask> => {
    const response = await api.get<PendingTask>(`/blockchains/${blockchain}/xpub`, {
      query: {
        asyncQuery: true,
        xpub: addresses && addresses.length > 0 ? addresses[0] : undefined,
      },
      validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
    });
    return PendingTaskSchema.parse(response);
  };

  const detectUniswapV3Positions = async (chain: string, address: string): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(`/blockchains/${chain}/uniswap/v3/positions/detect`, {
      address,
      asyncQuery: true,
    }, {
      validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
    });
    return PendingTaskSchema.parse(response);
  };

  const fetchDetectedTokensTask = async (chain: string, addresses: string[]): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      `/blockchains/${chain}/tokens/detect`,
      {
        addresses,
        asyncQuery: true,
      },
      {
        validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
      },
    );
    return PendingTaskSchema.parse(response);
  };

  const fetchDetectedTokens = async (chain: string, addresses: string[] | null): Promise<EvmTokensRecord> => {
    const response = await api.post<EvmTokensRecord>(
      `/blockchains/${chain}/tokens/detect`,
      {
        addresses,
        onlyCache: true,
      },
      {
        validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
      },
    );
    return EvmTokensRecord.parse(response);
  };

  const deleteModuleData = async (module: Nullable<PurgeableModule> = null): Promise<boolean> => {
    const url = module ? `/blockchains/eth/modules/${module}/data` : `/blockchains/eth/modules/data`;
    return api.delete<boolean>(url);
  };

  return {
    deleteModuleData,
    detectUniswapV3Positions,
    fetchDetectedTokens,
    fetchDetectedTokensTask,
    queryBlockchainBalances,
    queryXpubBalances,
    refreshBlockchainBalances,
  };
}
