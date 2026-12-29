import { server } from '@test/setup-files/server';
import { http, HttpResponse } from 'msw';
import { afterEach, assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { IncompleteUpgradeError, SyncConflictError } from '@/modules/auth/login';
import { getClientId } from '@/modules/core/api/client-id';
import { TASKS_TIMEOUT } from '@/modules/core/api/constants';
import { ApiKeyMissingError, ApiRequestError, ApiValidationError, IncompleteQueryError } from '@/modules/core/api/types/errors';
import { TaskNotFoundError } from '@/modules/core/tasks/types';
import { useTaskApi } from './use-task-api';

const backendUrl = process.env.VITE_BACKEND_URL;

describe('composables/api/task', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it('should discard unread outcomes without parsing their payloads', async () => {
    server.use(http.get(`${backendUrl}/api/1/tasks/35`, ({ request }) => {
      expect(request.headers.get('X-Rotki-Client-Id')).toBe(getClientId());
      return HttpResponse.json({ result: { outcome: { message: 'down', result: null }, status_code: 502 } });
    }));
    await expect(useTaskApi().discardTaskResult(35)).resolves.toBeUndefined();
  });

  it('should time out a stalled discard even with a logout signal', async () => {
    vi.useFakeTimers();
    const controller = new AbortController();
    vi.spyOn(globalThis, 'fetch').mockImplementationOnce(async (_url, init) => {
      vi.advanceTimersByTime(TASKS_TIMEOUT);
      init?.signal?.throwIfAborted();
      return new Response();
    });

    await expect(useTaskApi().discardTaskResult(36, controller.signal)).rejects.toThrow('timed out');
    expect(controller.signal.aborted).toBe(false);
  });

  describe('queryTasks', () => {
    it('should fetch list of pending and completed tasks', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks`, () =>
          HttpResponse.json({
            result: {
              pending: [1, 2, 3],
              completed: [4, 5],
            },
            message: '',
          })),
      );

      const { queryTasks } = useTaskApi();
      const result = await queryTasks();

      expect(result.pending).toEqual([1, 2, 3]);
      expect(result.completed).toEqual([4, 5]);
    });

    it('should handle empty task lists', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks`, () =>
          HttpResponse.json({
            result: {
              pending: [],
              completed: [],
            },
            message: '',
          })),
      );

      const { queryTasks } = useTaskApi();
      const result = await queryTasks();

      expect(result.pending).toEqual([]);
      expect(result.completed).toEqual([]);
    });

    it('should throw error on failure', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks`, () =>
          HttpResponse.json({
            result: null,
            message: 'Failed to query tasks',
          })),
      );

      const { queryTasks } = useTaskApi();

      await expect(queryTasks())
        .rejects
        .toThrow('Failed to query tasks');
    });
  });

  describe('queryTaskResult', () => {
    it('should fetch completed task result', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: { data: 'test-data' },
                message: '',
              },
              status: 'completed',
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();
      const result = await queryTaskResult<{ data: string }>(123);

      expect(result.result).toEqual({ data: 'test-data' });
      expect(result.message).toBe('');
    });

    it('should hand back the status code the backend reports beside a result it does not raise for', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: { result: 12, message: 'Remaining amount error during ACB calculation' },
              status: 'completed',
              status_code: 409,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      expect(await queryTaskResult<number>(123)).toEqual({
        message: 'Remaining amount error during ACB calculation',
        result: 12,
        statusCode: 409,
      });
    });

    it('should keep chain-keyed settings keyed by the chain id', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: { settings: { disabled_chain_queries: { base: [], polygon_pos: [] } } },
                message: '',
              },
              status: 'completed',
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();
      const result = await queryTaskResult<{ settings: { disabledChainQueries: Record<string, string[]> } }>(123);

      expect(Object.keys(result.result.settings.disabledChainQueries).sort()).toStrictEqual(['base', 'polygon_pos']);
    });

    it('should throw TaskNotFoundError on 404', async () => {
      const request = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        Response.json({ result: null, message: 'Task not found' }, { status: 404 }),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(999))
        .rejects
        .toThrow(TaskNotFoundError);
      expect(request).toHaveBeenCalledWith(`${backendUrl}/api/1/tasks/999`, expect.any(Object));
      expect(request.mock.calls[0][1]?.method ?? 'GET').toBe('GET');
    });

    it('should throw IncompleteUpgradeError on statusCode 300 with empty result', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: {},
                message: 'Upgrade incomplete',
              },
              status: 'completed',
              statusCode: 300,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow(IncompleteUpgradeError);
    });

    it('should throw SyncConflictError on statusCode 300 with conflict data', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: {
                  local_last_modified: 1700000000,
                  remote_last_modified: 1700100000,
                },
                message: 'Sync conflict detected',
              },
              status: 'completed',
              statusCode: 300,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow(SyncConflictError);
    });

    it('should throw ApiValidationError on statusCode 400', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: null,
                message: 'Validation failed',
              },
              status: 'completed',
              statusCode: 400,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow(ApiValidationError);
    });

    it('should throw ApiKeyMissingError on statusCode 424', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: null,
                message: 'Querying beaconcha.in failed due to missing API key',
              },
              status: 'completed',
              statusCode: 424,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow(ApiKeyMissingError);
    });

    it('should throw error on statusCode 502', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: null,
                message: 'Backend unavailable',
              },
              status: 'completed',
              statusCode: 502,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow('Backend unavailable');
    });

    it('should keep the cause on the error a 502 outcome raises', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: { cause: 'remote_rejected', message: 'Key rejected', result: null },
              status: 'completed',
              status_code: 502,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();
      const failure: unknown = await queryTaskResult(123).catch((error: unknown) => error);

      assert(failure instanceof ApiRequestError);
      expect(failure.failureCause).toBe('remote_rejected');
      expect(failure.status).toBe(502);
    });

    it('should hand back the cause of an outcome no status raises for', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: { cause: 'forbidden', message: 'No premium', result: null },
              status: 'completed',
              status_code: 403,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      expect(await queryTaskResult(123)).toMatchObject({ cause: 'forbidden', statusCode: 403 });
    });

    it('should throw IncompleteQueryError on statusCode 503', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: {
                result: false,
                message: 'Could not query all transactions',
              },
              status: 'completed',
              statusCode: 503,
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow(IncompleteQueryError);
    });

    it('should throw error when no outcome', async () => {
      server.use(
        http.get(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: {
              outcome: null,
              status: 'pending',
            },
            message: '',
          })),
      );

      const { queryTaskResult } = useTaskApi();

      await expect(queryTaskResult(123))
        .rejects
        .toThrow('No result');
    });
  });

  describe('cancelAsyncTask', () => {
    it('should cancel a task successfully', async () => {
      server.use(
        http.delete(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: true,
            message: '',
          })),
      );

      const { cancelAsyncTask } = useTaskApi();
      const result = await cancelAsyncTask(123);

      expect(result).toBe(true);
    });

    it('should throw TaskNotFoundError on 404', async () => {
      const request = vi.spyOn(globalThis, 'fetch').mockResolvedValueOnce(
        Response.json({ result: null, message: 'Task not found' }, { status: 404 }),
      );

      const { cancelAsyncTask } = useTaskApi();

      await expect(cancelAsyncTask(999))
        .rejects
        .toThrow(TaskNotFoundError);
      expect(request).toHaveBeenCalledWith(`${backendUrl}/api/1/tasks/999`, expect.any(Object));
      expect(request.mock.calls[0][1]?.method ?? 'GET').toBe('DELETE');
    });

    it('should throw error on failure', async () => {
      server.use(
        http.delete(`${backendUrl}/api/1/tasks/123`, () =>
          HttpResponse.json({
            result: null,
            message: 'Failed to cancel task',
          })),
      );

      const { cancelAsyncTask } = useTaskApi();

      await expect(cancelAsyncTask(123))
        .rejects
        .toThrow('Failed to cancel task');
    });
  });

  describe('client id header', () => {
    it('should send the window client id when listing, reading and cancelling tasks', async () => {
      const seen: Record<string, string | null> = {};
      server.use(
        http.get(`${backendUrl}/api/1/tasks`, ({ request }) => {
          seen.list = request.headers.get('X-Rotki-Client-Id');
          return HttpResponse.json({ result: { pending: [], completed: [] }, message: '' });
        }),
        http.get(`${backendUrl}/api/1/tasks/7`, ({ request }) => {
          seen.read = request.headers.get('X-Rotki-Client-Id');
          return HttpResponse.json({ result: { status: 'completed', outcome: { result: true, message: '' } }, message: '' });
        }),
        http.delete(`${backendUrl}/api/1/tasks/7`, ({ request }) => {
          seen.cancel = request.headers.get('X-Rotki-Client-Id');
          return HttpResponse.json({ result: true, message: '' });
        }),
      );
      const { cancelAsyncTask, queryTaskResult, queryTasks } = useTaskApi();

      await queryTasks();
      await queryTaskResult(7);
      await cancelAsyncTask(7);

      const id = getClientId();
      expect(seen).toStrictEqual({ list: id, read: id, cancel: id });
    });
  });
});
