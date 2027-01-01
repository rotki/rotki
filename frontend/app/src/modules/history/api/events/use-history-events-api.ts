import type { QueryExchangeEventsPayload } from '@/modules/balances/types/exchanges';
import type { CollectionResponse } from '@/modules/core/common/collection';
import type { AddHistoryEventPayload, HistoryEventExportPayload, HistoryEventRequestPayload, ModifyHistoryEventPayload } from '@/modules/history/events/request-types';
import { omit } from 'es-toolkit';
import { z } from 'zod';
import { api } from '@/modules/core/api/rotki-api';
import {
  VALID_TASK_STATUS,
  VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
  VALID_WITH_SESSION_AND_EXTERNAL_SERVICE,
} from '@/modules/core/api/utils';
import { type ActionDataEntry, ActionDataEntryArraySchema, type ActionStatus } from '@/modules/core/common/action';
import { downloadFileByUrl } from '@/modules/core/common/file/download';
import { getFilename } from '@/modules/core/common/file/file';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { type PendingTask, PendingTaskSchema } from '@/modules/core/tasks/types';
import {
  type AddTransactionHashPayload,
  HistoryEventDetail,
  type PullEthBlockEventPayload,
  type PullTransactionPayload,
  type RepullingEthStakingPayload,
  type RepullingExchangeEventsPayload,
  type RepullingTransactionPayload,
  type TransactionRequestPayload,
} from '@/modules/history/events/event-payloads';
import { HistoryEventTypeData } from '@/modules/history/events/event-type';
import { withLocationScope } from '@/modules/history/events/location-scope';
import { type HistoryEventCollectionRow, HistoryEventsCollectionResponse, type OnlineHistoryEventsRequestPayload } from '@/modules/history/events/schemas';

const TransactionStatusSchema = z.object({
  evmLastQueriedTs: z.number(),
  exchangesLastQueriedTs: z.number(),
  hasEvmAccounts: z.boolean(),
  hasExchangesAccounts: z.boolean(),
  undecodedTxCount: z.number(),
});

export type TransactionStatus = z.infer<typeof TransactionStatusSchema>;

export const EvmTransactionLookupResultSchema = z.object({
  blockNumber: z.number(),
  evmChain: z.string(),
  fromAddress: z.string(),
  gas: z.string(),
  gasPrice: z.string(),
  gasUsed: z.string(),
  nonce: z.number(),
  timestamp: z.number(),
  toAddress: z.string().nullable(),
  txHash: z.string(),
  value: z.string(),
  wasFetched: z.boolean(),
});

export type EvmTransactionLookupResult = z.infer<typeof EvmTransactionLookupResultSchema>;

export interface EvmTransactionLookupPayload {
  txHash: string;
  evmChain: string;
  relatedAddress: string;
}

interface UseHistoryEventsApiReturn {
  fetchTransactionsTask: (payload: TransactionRequestPayload) => Promise<PendingTask>;
  deleteTransactions: (chain: string, txRef?: string) => Promise<boolean>;
  pullAndRecodeTransactionRequest: (payload: PullTransactionPayload) => Promise<PendingTask>;
  getUndecodedTransactionsBreakdown: () => Promise<PendingTask>;
  decodeTransactions: (chains: string, ignoreCache?: boolean) => Promise<PendingTask>;
  addHistoryEvent: (event: AddHistoryEventPayload) => Promise<{ identifier: number }>;
  editHistoryEvent: (event: ModifyHistoryEventPayload) => Promise<boolean>;
  deleteHistoryEvent: (
    filter: Omit<HistoryEventRequestPayload, 'aggregateByGroupIds' | 'inclusiveEndSecond' | 'limit' | 'offset'>,
    forceDelete?: boolean,
  ) => Promise<boolean>;
  getEventDetails: (identifier: number) => Promise<HistoryEventDetail>;
  getHistoryEventGroupPosition: (groupIdentifier: string, payload?: Partial<HistoryEventRequestPayload>) => Promise<number>;
  addTransactionHash: (payload: AddTransactionHashPayload) => Promise<PendingTask>;
  hasPendingTransactions: (payload: RepullingTransactionPayload) => Promise<boolean>;
  repullingTransactions: (payload: RepullingTransactionPayload) => Promise<PendingTask>;
  repullingEthStakingEvents: (payload: RepullingEthStakingPayload) => Promise<PendingTask>;
  repullingExchangeEvents: (payload: RepullingExchangeEventsPayload) => Promise<PendingTask>;
  getTransactionTypeMappings: () => Promise<HistoryEventTypeData>;
  getHistoryEventCounterpartiesData: () => Promise<ActionDataEntry[]>;
  fetchHistoryEvents: (payload: HistoryEventRequestPayload, options?: { tags?: string[] }) => Promise<CollectionResponse<HistoryEventCollectionRow>>;
  queryOnlineHistoryEvents: (payload: OnlineHistoryEventsRequestPayload) => Promise<PendingTask>;
  queryExchangeEvents: (payload: QueryExchangeEventsPayload) => Promise<PendingTask>;
  exportHistoryEventsCSV: (filters: HistoryEventExportPayload, directoryPath?: string) => Promise<PendingTask>;
  downloadHistoryEventsCSV: (filePath: string) => Promise<ActionStatus>;
  deleteStakeEvents: (entryType: string) => Promise<boolean>;
  pullAndRecodeEthBlockEventRequest: (payload: PullEthBlockEventPayload) => Promise<PendingTask>;
  getTransactionStatusSummary: () => Promise<TransactionStatus>;
  lookupEvmTransaction: (payload: EvmTransactionLookupPayload) => Promise<PendingTask>;
}

export function useHistoryEventsApi(): UseHistoryEventsApiReturn {
  const internalTransactions = async <T>(
    payload: TransactionRequestPayload,
    asyncQuery: boolean,
  ): Promise<T> => api.post<T>(
    '/blockchains/transactions',
    {
      accounts: payload.accounts,
      asyncQuery,
      toTimestamp: payload.toTimestamp,
    },
    {
      filterEmptyProperties: true,
      validStatuses: VALID_WITH_PARAMS_SESSION_AND_EXTERNAL_SERVICE,
    },
  );

  const fetchTransactionsTask = async (
    payload: TransactionRequestPayload,
  ): Promise<PendingTask> => {
    const response = await internalTransactions<PendingTask>(payload, true);
    return PendingTaskSchema.parse(response);
  };

  const deleteTransactions = async (chain: string, txRef?: string): Promise<boolean> => api.delete<boolean>('/blockchains/transactions', {
    body: chain ? { chain, txRef } : null,
  });

  const pullAndRecodeTransactionRequest = async (
    payload: PullTransactionPayload,
  ): Promise<PendingTask> => {
    const response = await api.put<PendingTask>(
      `/blockchains/transactions/decode`,
      {
        asyncQuery: true,
        ...payload,
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const getUndecodedTransactionsBreakdown = async (): Promise<PendingTask> => {
    const response = await api.get<PendingTask>(`/blockchains/transactions/decode`, {
      query: { asyncQuery: true },
    });

    return PendingTaskSchema.parse(response);
  };

  const decodeTransactions = async (
    chain: string,
    ignoreCache = false,
  ): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      `/blockchains/transactions/decode`,
      {
        asyncQuery: true,
        chain,
        ...(ignoreCache ? { ignoreCache } : {}),
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const addHistoryEvent = async (event: AddHistoryEventPayload): Promise<{ identifier: number }> => api.put<{ identifier: number }>(
    '/history/events',
    event,
  );

  const editHistoryEvent = async (event: ModifyHistoryEventPayload): Promise<boolean> => api.patch<boolean>('/history/events', event);

  const deleteHistoryEvent = async (
    filter: Omit<HistoryEventRequestPayload, 'aggregateByGroupIds' | 'limit' | 'offset'>,
    forceDelete = false,
  ): Promise<boolean> => api.delete<boolean>('/history/events', {
    body: { forceDelete, ...withLocationScope(filter) },
  });

  const getEventDetails = async (identifier: number): Promise<HistoryEventDetail> => {
    const response = await api.get<HistoryEventDetail>('/history/events/details', {
      query: { identifier },
    });
    return HistoryEventDetail.parse(response);
  };

  const getHistoryEventGroupPosition = async (groupIdentifier: string, payload?: Partial<HistoryEventRequestPayload>): Promise<number> => {
    const response = await api.post<{ position: number }>('/history/events/position', {
      groupIdentifier,
      ...withLocationScope(omit(payload ?? {}, ['aggregateByGroupIds', 'limit', 'offset', 'orderByAttributes', 'ascending'])),
    }, {
      filterEmptyProperties: true,
    });
    return response.position;
  };

  const addTransactionHash = async (payload: AddTransactionHashPayload): Promise<PendingTask> => {
    const response = await api.put<PendingTask>(
      '/blockchains/transactions',
      { ...payload, asyncQuery: true, returnStatus: true },
      { validStatuses: VALID_TASK_STATUS },
    );
    return PendingTaskSchema.parse(response);
  };

  const hasPendingTransactions = async (payload: RepullingTransactionPayload): Promise<boolean> => {
    const response = await api.get<unknown>('/blockchains/transactions/refetch', { query: { ...payload } });
    return z.object({ needsDecoding: z.boolean() }).parse(response).needsDecoding;
  };

  const repullingTransactions = async (payload: RepullingTransactionPayload): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      '/blockchains/transactions/refetch',
      {
        ...payload,
        asyncQuery: true,
      },
      {
        validStatuses: VALID_TASK_STATUS,
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const repullingEthStakingEvents = async (payload: RepullingEthStakingPayload): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      '/blockchains/eth2/events/refetch',
      {
        ...payload,
        asyncQuery: true,
      },
      {
        validStatuses: VALID_WITH_SESSION_AND_EXTERNAL_SERVICE,
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const repullingExchangeEvents = async (payload: RepullingExchangeEventsPayload): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      '/history/events/query/exchange/range',
      {
        ...omit(payload, ['label']),
        asyncQuery: true,
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const getTransactionTypeMappings = async (): Promise<HistoryEventTypeData> => {
    const response = await api.get<HistoryEventTypeData>('/history/events/type_mappings');

    return HistoryEventTypeData.parse(response);
  };

  const getHistoryEventCounterpartiesData = async (): Promise<ActionDataEntry[]> => {
    const response = await api.get<ActionDataEntry[]>('/history/events/counterparties');
    return ActionDataEntryArraySchema.parse(response);
  };

  const fetchHistoryEvents = async (
    payload: HistoryEventRequestPayload,
    options?: { tags?: string[] },
  ): Promise<CollectionResponse<HistoryEventCollectionRow>> => {
    const response = await api.post<CollectionResponse<HistoryEventCollectionRow>>(
      '/history/events',
      withLocationScope(payload),
      {
        dedupe: true,
        maxQueueTime: 120_000,
        tags: options?.tags,
        timeout: 90_000,
      },
    );

    return HistoryEventsCollectionResponse.parse(response);
  };

  const queryOnlineHistoryEvents = async (payload: OnlineHistoryEventsRequestPayload): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      '/history/events/query',
      payload,
    );

    return PendingTaskSchema.parse(response);
  };

  const queryExchangeEvents = async (payload: QueryExchangeEventsPayload): Promise<PendingTask> => {
    const response = await api.post<PendingTask>(
      '/history/events/query/exchange',
      {
        ...payload,
        asyncQuery: true,
      },
    );
    return PendingTaskSchema.parse(response);
  };

  const exportHistoryEventsCSV = async (
    filters: HistoryEventExportPayload & { accounts?: [] },
    directoryPath?: string,
  ): Promise<PendingTask> => {
    const requestBody = {
      asyncQuery: true,
      directoryPath,
      ...withLocationScope(omit(filters, ['accounts'])),
    };
    const url = '/history/events/export';

    const response = directoryPath
      ? await api.post<PendingTask>(url, requestBody)
      : await api.put<PendingTask>(url, requestBody);

    return PendingTaskSchema.parse(response);
  };

  const downloadHistoryEventsCSV = async (filePath: string): Promise<ActionStatus> => {
    try {
      const fullUrl = api.buildUrl('history/events/export/download', { filePath });
      downloadFileByUrl(fullUrl, getFilename(filePath));
      return { success: true };
    }
    catch (error: unknown) {
      return { message: getErrorMessage(error), success: false };
    }
  };

  const deleteStakeEvents = async (entryType: string): Promise<boolean> => api.delete<boolean>('/blockchains/eth2/stake/events', {
    body: { entryType },
  });

  const pullAndRecodeEthBlockEventRequest = async (
    payload: PullEthBlockEventPayload,
  ): Promise<PendingTask> => {
    const response = await api.put<PendingTask>(
      '/blockchains/eth2/stake/events',
      {
        asyncQuery: true,
        ...payload,
      },
    );

    return PendingTaskSchema.parse(response);
  };

  const lookupEvmTransaction = async (payload: EvmTransactionLookupPayload): Promise<PendingTask> => {
    const response = await api.get<PendingTask>('/blockchains/evm/transactions/lookup', {
      query: {
        asyncQuery: true,
        ...payload,
      },
      validStatuses: VALID_TASK_STATUS,
    });

    return PendingTaskSchema.parse(response);
  };

  const getTransactionStatusSummary = async (): Promise<TransactionStatus> => {
    const response = await api.get<TransactionStatus>('/history/status/summary');

    return TransactionStatusSchema.parse(response);
  };

  return {
    addHistoryEvent,
    addTransactionHash,
    decodeTransactions,
    deleteHistoryEvent,
    deleteStakeEvents,
    deleteTransactions,
    downloadHistoryEventsCSV,
    editHistoryEvent,
    exportHistoryEventsCSV,
    fetchHistoryEvents,
    fetchTransactionsTask,
    getEventDetails,
    getHistoryEventGroupPosition,
    getHistoryEventCounterpartiesData,
    getTransactionStatusSummary,
    getTransactionTypeMappings,
    getUndecodedTransactionsBreakdown,
    lookupEvmTransaction,
    pullAndRecodeEthBlockEventRequest,
    pullAndRecodeTransactionRequest,
    queryExchangeEvents,
    queryOnlineHistoryEvents,
    repullingEthStakingEvents,
    repullingExchangeEvents,
    hasPendingTransactions,
    repullingTransactions,
  };
}
