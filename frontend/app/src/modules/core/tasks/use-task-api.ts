import type { ActionResult } from '@rotki/common';
import { isEmpty } from 'es-toolkit/compat';
import { ofetch } from 'ofetch';
import { IncompleteUpgradeError, SyncConflictError, SyncConflictPayload } from '@/modules/auth/login';
import { combineAbortSignals } from '@/modules/core/api/abort-signals';
import { CHAIN_KEYED_SETTINGS, DEFAULT_TIMEOUT, TASKS_TIMEOUT } from '@/modules/core/api/constants';
import { type CarriesFailureCause, parseFailureCause } from '@/modules/core/api/failure-cause';
import { transformRequestHeaders } from '@/modules/core/api/request-transformers';
import { api } from '@/modules/core/api/rotki-api';
import { camelCaseTransformer } from '@/modules/core/api/transformers';
import { ApiKeyMissingError, ApiRequestError, ApiValidationError, IncompleteQueryError } from '@/modules/core/api/types/errors';
import { HTTPStatus } from '@/modules/core/api/types/http';
import { VALID_TASK_STATUS } from '@/modules/core/api/utils';
import { type CompletedTaskOutcome, type PendingTask, PendingTaskSchema, TaskNotFoundError, type TaskResultResponse, type TaskStatus } from '@/modules/core/tasks/types';

type TriggerTaskType =
  | 'historical_balance_processing'
  | 'cost_basis_reprocessing'
  | 'asset_movement_matching'
  | 'bridge_matching'
  | 'current_balance_detection';

interface SchedulerStateResponse {
  enabled: boolean;
}

interface UseTaskApiReturn {
  discardTaskResult: (id: number, signal?: AbortSignal) => Promise<void>;
  queryTasks: (sessionless?: boolean) => Promise<TaskStatus>;
  queryTaskResult: <T>(id: number) => Promise<CompletedTaskOutcome<T>>;
  cancelAsyncTask: (id: number) => Promise<boolean>;
  triggerTask: (task: TriggerTaskType) => Promise<PendingTask>;
  setSchedulerState: (enabled: boolean) => Promise<SchedulerStateResponse>;
}

/**
 * Translates the status code the backend reports inside a task outcome into the matching error.
 *
 * A 300 with a non-object result is deliberately not an error: the caller then treats the outcome as a
 * normal result, which is the behaviour the nested checks here preserve.
 */
function raiseForOutcomeStatus<T>(statusCode: number | undefined, outcome: ActionResult<T> & CarriesFailureCause): void {
  const { cause, message, result } = outcome;
  const options = { failureCause: parseFailureCause(cause), status: statusCode };

  if (statusCode === HTTPStatus.MULTIPLE_CHOICES) {
    if (typeof result !== 'object')
      return;

    if (isEmpty(result))
      throw new IncompleteUpgradeError(message);

    throw new SyncConflictError(message, { payload: SyncConflictPayload.parse(result) });
  }

  if (statusCode === HTTPStatus.BAD_REQUEST)
    throw new ApiValidationError(message, options);

  if (statusCode === HTTPStatus.FAILED_DEPENDENCY)
    throw new ApiKeyMissingError(message, options);

  if (statusCode === HTTPStatus.BAD_GATEWAY)
    throw new ApiRequestError(message, options);

  if (statusCode === HTTPStatus.SERVICE_UNAVAILABLE)
    throw new IncompleteQueryError(message, options);
}

export function useTaskApi(): UseTaskApiReturn {
  const queryTasks = async (sessionless = false): Promise<TaskStatus> => api.get<TaskStatus>('/tasks', {
    sessionless,
    timeout: TASKS_TIMEOUT,
    validStatuses: VALID_TASK_STATUS,
    retry: true,
  });

  /** Reading consumes the outcome, even a failed one. Never parse an abandoned payload into JS objects. */
  const discardTaskResult = async (id: number, cancellation = new AbortController().signal): Promise<void> => {
    const { dispose, signal } = combineAbortSignals(cancellation, undefined, TASKS_TIMEOUT);
    const response = await ofetch.raw(`/tasks/${id}`, {
      baseURL: api.baseURL,
      headers: transformRequestHeaders(),
      ignoreResponseError: true,
      responseType: 'blob',
      retry: false,
      signal,
    }).finally(dispose);
    if (!response.ok && response.status !== HTTPStatus.NOT_FOUND)
      throw new Error(`Failed to discard task ${id} (HTTP ${response.status})`);
  };

  /**
   * Fetches a task result by id, translating the task-specific status codes into errors.
   *
   * @remarks
   * The chain-keyed camelCase exemption is declared here rather than on a request: login and
   * account creation return the user's settings as a task result, and this is the one fetch every
   * task result comes through, so there is no settings request to hang it on.
   *
   * @throws TaskNotFoundError on 404
   * @throws IncompleteUpgradeError on 300 with an empty result
   * @throws SyncConflictError on 300 carrying conflict data
   * @throws ApiValidationError on 400
   * @throws IncompleteQueryError on 503
   * @returns the outcome with the status code beside it, for the handler's failure checks
   */
  const queryTaskResult = async <T>(id: number): Promise<CompletedTaskOutcome<T>> => {
    const response = await ofetch.raw<ActionResult<TaskResultResponse<ActionResult<T>>>>(`/tasks/${id}`, {
      baseURL: api.baseURL,
      headers: transformRequestHeaders(),
      timeout: TASKS_TIMEOUT,
      ignoreResponseError: true,
      parseResponse: (text: string) => camelCaseTransformer(JSON.parse(text), CHAIN_KEYED_SETTINGS),
    });

    const status = response.status;

    // Handle 404 - task not found
    if (status === HTTPStatus.NOT_FOUND)
      throw new TaskNotFoundError(`Task with id ${id} not found`);

    const data = response._data;

    if (!data?.result)
      throw new Error(data?.message ?? 'No result');

    const { outcome, statusCode } = data.result;

    if (outcome) {
      raiseForOutcomeStatus(statusCode, outcome);
      return { ...outcome, statusCode };
    }

    throw new Error('No result');
  };

  /**
   * Cancels an async task by ID.
   * @returns true if successfully cancelled
   * @throws TaskNotFoundError if task doesn't exist
   */
  const cancelAsyncTask = async (id: number): Promise<boolean> => {
    const response = await ofetch.raw<ActionResult<boolean>>(`/tasks/${id}`, {
      method: 'DELETE',
      baseURL: api.baseURL,
      headers: transformRequestHeaders(),
      timeout: DEFAULT_TIMEOUT,
      ignoreResponseError: true,
      parseResponse: (text: string) => camelCaseTransformer(JSON.parse(text)),
    });

    const status = response.status;

    // Handle 404 - task not found
    if (status === HTTPStatus.NOT_FOUND)
      throw new TaskNotFoundError(`Task with id ${id} not found`);

    const data = response._data;

    if (!data?.result)
      throw new Error(data?.message ?? 'Failed to cancel task');

    return data.result;
  };

  /**
   * Triggers a specific task type.
   * @param task - The type of task to trigger
   * @returns PendingTask with task ID
   */
  const triggerTask = async (task: TriggerTaskType): Promise<PendingTask> => {
    const response = await api.post<PendingTask>('/tasks/trigger', {
      asyncQuery: true,
      task,
    });
    return PendingTaskSchema.parse(response);
  };

  /**
   * Enables or disables the periodic task scheduler.
   * Should be called once initial data loading is complete.
   * @param enabled - Whether to enable the scheduler
   * @returns The new scheduler state
   */
  const setSchedulerState = async (enabled: boolean): Promise<SchedulerStateResponse> =>
    api.put<SchedulerStateResponse>('/tasks/scheduler', { enabled });

  return {
    cancelAsyncTask,
    discardTaskResult,
    queryTaskResult,
    queryTasks,
    setSchedulerState,
    triggerTask,
  };
}
