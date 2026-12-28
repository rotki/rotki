import type { DataIssueError } from '@/modules/history/data-issues/types';
import { omit } from 'es-toolkit';
import { FetchError } from 'ofetch';
import { fromAsync, type ResultAsync } from 'plainfp/result-async';
import { api } from '@/modules/core/api/rotki-api';
import { snakeCaseTransformer } from '@/modules/core/api/transformers';
import { ApiValidationError } from '@/modules/core/api/types/errors';
import { HTTPStatus } from '@/modules/core/api/types/http';
import { mapCollectionResponse } from '@/modules/core/common/data/collection-utils';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { transformFilters } from '@/modules/core/table/param-sources';
import {
  type AccountingHealth,
  AccountingHealth as AccountingHealthSchema,
  type DataIssue,
  DataIssue as DataIssueSchema,
  type DataIssuesCollection,
  DataIssuesCollectionResponse,
  type DataIssuesRequestPayload,
} from '@/modules/history/data-issues/schemas';
import { PnlEventFilters } from '@/modules/history/pnl/pnl-filters';

const BASE = '/data_issues';

const VALID_STATUSES = { validStatuses: [HTTPStatus.OK, HTTPStatus.BAD_REQUEST] } as const;

/**
 * Classifies a thrown API error into the typed {@link DataIssueError} domain.
 *
 * @remarks
 * With {@link VALID_STATUSES}, a `400` arrives as an {@link ApiValidationError} wrapping the backend
 * validation data, and every other rejected status as a {@link FetchError} carrying `status`. Those
 * map as `404` to not-found, `409` to conflict (an invalid state transition), `400` to validation,
 * and anything else to network.
 *
 * @param cause - the value thrown by the failed request
 * @returns the typed error the UI branches on
 */
function toDataIssueError(cause: unknown): DataIssueError {
  const message = getErrorMessage(cause);
  if (cause instanceof FetchError && cause.status === 404)
    return { cause, message, type: 'not-found' };
  if (cause instanceof FetchError && cause.status === 409)
    return { cause, message, type: 'conflict' };
  // 400 validation errors arrive as ApiValidationError wrapping the backend's field data.
  if (cause instanceof ApiValidationError || (cause instanceof FetchError && cause.status === 400))
    return { cause, message, type: 'validation' };
  return { cause, message, type: 'network' };
}

interface UseDataIssuesApiReturn {
  getAccountingHealth: () => ResultAsync<AccountingHealth, DataIssueError>;
  listIssues: (payload: DataIssuesRequestPayload) => ResultAsync<DataIssuesCollection, DataIssueError>;
  getIssue: (id: number) => ResultAsync<DataIssue, DataIssueError>;
  dismissIssue: (id: number) => ResultAsync<DataIssue, DataIssueError>;
  reopenIssue: (id: number) => ResultAsync<DataIssue, DataIssueError>;
  resolveIssueManually: (id: number, note?: string, disposition?: string) => ResultAsync<DataIssue, DataIssueError>;
  retryAutoRemediation: (id: number) => ResultAsync<DataIssue, DataIssueError>;
}

export function useDataIssuesApi(): UseDataIssuesApiReturn {
  const getAccountingHealth = async (): ResultAsync<AccountingHealth, DataIssueError> =>
    fromAsync(async () => {
      const response = await api.get<unknown>(`${BASE}/diagnostics/health`, VALID_STATUSES);
      return AccountingHealthSchema.parse(response);
    }, toDataIssueError);

  const listIssues = async (
    payload: DataIssuesRequestPayload,
  ): ResultAsync<DataIssuesCollection, DataIssueError> =>
    fromAsync(async () => {
      const query = omit(payload, ['orderByAttributes', 'ascending', 'pnlEventFilters']);
      const events = payload.pnlEventFilters
        ? PnlEventFilters.strict().parse(JSON.parse(payload.pnlEventFilters))
        : undefined;
      const response = await api.get<unknown>(BASE, {
        ...VALID_STATUSES,
        filterEmptyProperties: { removeEmptyString: true },
        query: {
          ...query,
          ...(events ? { pnlEventFilters: JSON.stringify(snakeCaseTransformer(transformFilters(events, ['entryTypes']))) } : {}),
        },
      });
      return mapCollectionResponse(DataIssuesCollectionResponse.parse(response));
    }, toDataIssueError);

  const getIssue = async (id: number): ResultAsync<DataIssue, DataIssueError> =>
    fromAsync(async () => {
      const response = await api.get<unknown>(`${BASE}/${id}`, VALID_STATUSES);
      return DataIssueSchema.parse(response);
    }, toDataIssueError);

  const dismissIssue = async (id: number): ResultAsync<DataIssue, DataIssueError> =>
    fromAsync(async () => {
      const response = await api.patch<unknown>(`${BASE}/${id}/dismiss`, null, VALID_STATUSES);
      return DataIssueSchema.parse(response);
    }, toDataIssueError);

  const reopenIssue = async (id: number): ResultAsync<DataIssue, DataIssueError> =>
    fromAsync(async () => {
      const response = await api.patch<unknown>(`${BASE}/${id}/reopen`, null, VALID_STATUSES);
      return DataIssueSchema.parse(response);
    }, toDataIssueError);

  const resolveIssueManually = async (
    id: number,
    note?: string,
    disposition?: string,
  ): ResultAsync<DataIssue, DataIssueError> =>
    fromAsync(async () => {
      const body: { disposition?: string; note?: string } = {};
      if (note)
        body.note = note;
      if (disposition)
        body.disposition = disposition;
      const response = await api.patch<unknown>(
        `${BASE}/${id}/resolve_manually`,
        Object.keys(body).length > 0 ? body : null,
        VALID_STATUSES,
      );
      return DataIssueSchema.parse(response);
    }, toDataIssueError);

  const retryAutoRemediation = async (id: number): ResultAsync<DataIssue, DataIssueError> =>
    fromAsync(async () => {
      const response = await api.post<unknown>(`${BASE}/${id}/retry_auto_remediation`, null, VALID_STATUSES);
      return DataIssueSchema.parse(response);
    }, toDataIssueError);

  return {
    dismissIssue,
    getAccountingHealth,
    getIssue,
    listIssues,
    reopenIssue,
    resolveIssueManually,
    retryAutoRemediation,
  };
}
