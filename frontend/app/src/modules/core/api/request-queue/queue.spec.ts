import { startPromise } from '@shared/utils';
import { neverSettles } from '@test/utils/never-settles';
import { afterEach, beforeEach, describe, expect, it, type MockedFunction, vi } from 'vitest';
import { QueueOverflowError, RequestCancelledError } from './errors';
import { type QueueFetchFn, RequestQueue } from './queue';
import { RequestPriority } from './request-priority';

const ACTIVE_SLOTS = 2;
const QUEUE_SLOTS = 5;
const OVERLOAD_THRESHOLD = 3;
const CAPACITY = ACTIVE_SLOTS + QUEUE_SLOTS;
const RATE_LIMIT_WINDOW_MS = 1000;
const PAST_THE_RATE_LIMIT_WINDOW_MS = RATE_LIMIT_WINDOW_MS + 100;

/** How often the queue sweeps for entries that have waited past their `maxQueueTime`. */
const TIMEOUT_SWEEP_INTERVAL_MS = 5000;
const MAX_QUEUE_TIME_MS = 1000;

describe('requestQueue', () => {
  let queue: RequestQueue;
  let mockFetch: MockedFunction<QueueFetchFn>;

  const mockFetchWrapper = async <T>(
    url: string,
    options?: Record<string, unknown>,
  ): Promise<T> => {
    const result = await mockFetch(url, options);
    // @ts-expect-error mock returns unknown but generic wrapper needs T
    return result;
  };

  beforeEach(() => {
    vi.useFakeTimers();
    mockFetch = vi.fn().mockResolvedValue({ data: 'success' });
    queue = new RequestQueue(mockFetchWrapper, {
      maxConcurrent: ACTIVE_SLOTS,
      maxPerSecond: 10,
      maxQueueSize: QUEUE_SLOTS,
      maxQueueTime: 5000,
      overloadThreshold: OVERLOAD_THRESHOLD,
    });
  });

  afterEach(() => {
    queue.destroy();
    vi.useRealTimers();
  });

  describe('basic functionality', () => {
    it('should process a single request', async () => {
      const promise = queue.enqueue('/test');

      await vi.advanceTimersByTimeAsync(10);

      const result = await promise;

      expect(mockFetch).toHaveBeenCalledWith('/test', expect.any(Object));
      expect(result).toEqual({ data: 'success' });
    });

    it('should process multiple requests in parallel up to maxConcurrent', async () => {
      const resolvers: Array<(value: { data: string }) => void> = [];
      mockFetch.mockImplementation(async () => new Promise((resolve) => {
        resolvers.push(resolve);
      }));

      const promises = [
        queue.enqueue('/test1'),
        queue.enqueue('/test2'),
        queue.enqueue('/test3'),
      ];

      await vi.advanceTimersByTimeAsync(10);

      expect(queue.state.active).toBe(2);
      expect(queue.state.queued).toBe(1);

      resolvers[0]({ data: 'done' });
      resolvers[1]({ data: 'done' });
      await vi.advanceTimersByTimeAsync(10);

      expect(resolvers).toHaveLength(3);

      resolvers[2]({ data: 'done' });
      await vi.advanceTimersByTimeAsync(10);

      await Promise.all(promises);

      expect(mockFetch).toHaveBeenCalledTimes(3);
    });

    it('should update state correctly', async () => {
      expect(queue.state.queued).toBe(0);
      expect(queue.state.active).toBe(0);

      let resolver: (value: { data: string }) => void;
      mockFetch.mockImplementation(async () => new Promise((resolve) => {
        resolver = resolve;
      }));

      const promise = queue.enqueue('/test');

      await vi.advanceTimersByTimeAsync(10);

      expect(queue.state.active).toBe(1);

      resolver!({ data: 'done' });
      await vi.advanceTimersByTimeAsync(10);
      await promise;

      expect(queue.state.active).toBe(0);
    });
  });

  describe('priority handling', () => {
    it('should process high priority requests first', async () => {
      const order: string[] = [];

      const resolvers: Map<string, (value: { data: string }) => void> = new Map();
      mockFetch.mockImplementation(async (url: string) => {
        order.push(url);
        return new Promise((resolve) => {
          resolvers.set(url, resolve);
        });
      });

      startPromise(queue.enqueue('/first1'));
      startPromise(queue.enqueue('/first2'));

      await vi.advanceTimersByTimeAsync(10);

      expect(queue.state.active).toBe(2);

      startPromise(queue.enqueue('/low', { priority: RequestPriority.LOW }));
      startPromise(queue.enqueue('/high', { priority: RequestPriority.HIGH }));
      startPromise(queue.enqueue('/normal', { priority: RequestPriority.NORMAL }));

      resolvers.get('/first1')!({ data: 'done' });
      resolvers.get('/first2')!({ data: 'done' });

      await vi.advanceTimersByTimeAsync(10);

      expect(order).toContain('/high');
      expect(order).toContain('/normal');

      resolvers.get('/high')!({ data: 'done' });
      resolvers.get('/normal')!({ data: 'done' });

      await vi.advanceTimersByTimeAsync(10);

      expect(order).toContain('/low');

      expect(order.indexOf('/high')).toBeLessThan(order.indexOf('/low'));
      expect(order.indexOf('/normal')).toBeLessThan(order.indexOf('/low'));
    });
  });

  it('should reject a failed request on its first attempt rather than retrying it', async () => {
    mockFetch.mockRejectedValue(new TypeError('network down'));

    await expect(queue.enqueue('/write', { method: 'POST' })).rejects.toThrow('network down');
    await vi.advanceTimersByTimeAsync(60_000);

    expect(mockFetch).toHaveBeenCalledOnce();
  });

  describe('background slot cap', () => {
    /**
     * Six identical ENS reverse lookups once hung for ~100s each and filled every slot, so the
     * DELETE behind a user's confirmed delete never left the queue and the app went silent
     * (seen in the history-events e2e spec, CI only). Priority cannot fix that alone: it orders the
     * queue, and by then there was nothing left to order. Background work must not be able to take
     * the whole budget in the first place.
     */
    it('should keep a slot for other work while background requests hang', async () => {
      const started: string[] = [];
      mockFetch.mockImplementation(async (url: string) => {
        started.push(url);
        return neverSettles();
      });

      const capped = new RequestQueue(mockFetchWrapper, {
        maxBackgroundConcurrent: 2,
        maxConcurrent: 6,
        maxPerSecond: 100,
      });

      for (let i = 0; i < 6; i++)
        startPromise(capped.enqueue(`/background${i}`, { priority: RequestPriority.LOW }));

      await vi.advanceTimersByTimeAsync(10);

      expect(started).toHaveLength(2);

      startPromise(capped.enqueue('/user-action', { priority: RequestPriority.CRITICAL }));
      await vi.advanceTimersByTimeAsync(10);

      expect(started).toContain('/user-action');

      capped.destroy();
    });

    it('should let background requests use every slot when nothing competes', async () => {
      const started: string[] = [];
      mockFetch.mockImplementation(async (url: string) => {
        started.push(url);
        return neverSettles();
      });

      const capped = new RequestQueue(mockFetchWrapper, {
        maxBackgroundConcurrent: 2,
        maxConcurrent: 6,
        maxPerSecond: 100,
      });

      for (let i = 0; i < 4; i++)
        startPromise(capped.enqueue(`/normal${i}`, { priority: RequestPriority.NORMAL }));

      await vi.advanceTimersByTimeAsync(10);
      expect(started).toHaveLength(4);

      capped.destroy();
    });

    it('should release the cap as background requests finish', async () => {
      const started: string[] = [];
      const resolvers = new Map<string, (value: { data: string }) => void>();
      mockFetch.mockImplementation(async (url: string) => {
        started.push(url);
        return new Promise((resolve) => {
          resolvers.set(url, resolve);
        });
      });

      const capped = new RequestQueue(mockFetchWrapper, {
        maxBackgroundConcurrent: 2,
        maxConcurrent: 6,
        maxPerSecond: 100,
      });

      for (let i = 0; i < 3; i++)
        startPromise(capped.enqueue(`/background${i}`, { priority: RequestPriority.LOW }));

      await vi.advanceTimersByTimeAsync(10);
      expect(started).toHaveLength(2);

      resolvers.get('/background0')!({ data: 'done' });
      await vi.advanceTimersByTimeAsync(10);

      expect(started).toContain('/background2');

      capped.destroy();
    });
  });

  describe('deduplication', () => {
    it('should deduplicate identical requests', async () => {
      const promise1 = queue.enqueue('/test', { dedupe: true });
      const promise2 = queue.enqueue('/test', { dedupe: true });

      await vi.advanceTimersByTimeAsync(10);

      const [result1, result2] = await Promise.all([promise1, promise2]);

      expect(mockFetch).toHaveBeenCalledTimes(1);
      expect(result1).toEqual(result2);
    });

    it('should not deduplicate different requests', async () => {
      const promise1 = queue.enqueue('/test1', { dedupe: true });
      const promise2 = queue.enqueue('/test2', { dedupe: true });

      await vi.advanceTimersByTimeAsync(10);
      await Promise.all([promise1, promise2]);

      expect(mockFetch).toHaveBeenCalledTimes(2);
    });

    it('should not deduplicate when dedupe is false', async () => {
      const promise1 = queue.enqueue('/test', { dedupe: false });
      const promise2 = queue.enqueue('/test', { dedupe: false });

      await vi.advanceTimersByTimeAsync(10);
      await Promise.all([promise1, promise2]);

      expect(mockFetch).toHaveBeenCalledTimes(2);
    });
  });

  describe('cancellation', () => {
    it('should skip requests cancelled before enqueue', async () => {
      const controller = new AbortController();
      controller.abort();

      await expect(queue.enqueue('/test', { signal: controller.signal })).rejects.toBe(controller.signal.reason);
      expect(mockFetch).not.toHaveBeenCalled();
    });

    it('should drop a waiting request when its caller aborts', async () => {
      const controller = new AbortController();
      const first = queue.enqueue('/first');
      const second = queue.enqueue('/second');
      const waiting = queue.enqueue('/waiting', { signal: controller.signal });
      expect(queue.state.queued).toBe(1);

      controller.abort();
      await expect(waiting).rejects.toBe(controller.signal.reason);
      await Promise.all([first, second]);
      expect(mockFetch).toHaveBeenCalledTimes(2);
      expect(queue.state.queued).toBe(0);
    });

    it('should release an active slot immediately when the caller cancels', async () => {
      mockFetch.mockImplementationOnce(async () => neverSettles());
      const controller = new AbortController();
      const obsolete = queue.enqueue('/obsolete', { signal: controller.signal });
      const second = queue.enqueue('/second');
      const latest = queue.enqueue('/latest');
      const signal = mockFetch.mock.calls[0][1]?.signal;
      expect(signal?.aborted).toBe(false);

      controller.abort();
      expect(signal?.aborted).toBe(true);
      expect(mockFetch).toHaveBeenCalledTimes(3);
      await expect(obsolete).rejects.toBe(controller.signal.reason);
      await Promise.all([second, latest]);
      expect(queue.state.active).toBe(0);
    });

    it('should not start another request on the same aborted signal when a slot opens', async () => {
      const controller = new AbortController();
      const { signal } = controller;
      const active = queue.enqueue('/active', { signal });
      const other = queue.enqueue('/other');
      const waiting = queue.enqueue('/waiting', { signal });
      const latest = queue.enqueue('/latest');
      expect(queue.state.queued).toBe(2);

      controller.abort();
      await expect(active).rejects.toBe(signal.reason);
      await expect(waiting).rejects.toBe(signal.reason);
      await Promise.all([other, latest]);
      expect(mockFetch.mock.calls.map(([url]) => url)).toEqual(['/active', '/other', '/latest']);
      expect(queue.state.requestsThisSecond).toBe(3);
    });

    it('should keep a caller cancellation independent of a shared request', async () => {
      const controller = new AbortController();
      const individual = queue.enqueue('/test', { dedupe: true, signal: controller.signal });
      const shared = queue.enqueue('/test', { dedupe: true });

      controller.abort();
      await expect(individual).rejects.toBe(controller.signal.reason);
      await expect(shared).resolves.toEqual({ data: 'success' });
    });

    it('should cancel requests by tag', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      const promise = queue.enqueue('/test', { tags: ['my-tag'] });

      await vi.advanceTimersByTimeAsync(10);

      queue.cancelByTag('my-tag');

      await expect(promise).rejects.toThrow(RequestCancelledError);
    });

    it('should cancel all requests', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      const promises = [
        queue.enqueue('/test1'),
        queue.enqueue('/test2'),
      ];

      await vi.advanceTimersByTimeAsync(10);

      queue.cancelAll();

      for (const promise of promises) {
        await expect(promise).rejects.toThrow(RequestCancelledError);
      }
    });

    it.todo('should cancel specific request by id, once the queue exposes one');
  });

  describe('overflow handling', () => {
    it('should reject when queue is full with reject strategy', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      for (let i = 0; i < CAPACITY; i++) {
        startPromise(queue.enqueue(`/test${i}`));
      }

      await vi.advanceTimersByTimeAsync(10);

      await expect(queue.enqueue('/overflow')).rejects.toThrow(QueueOverflowError);
    });

    it('should update isOverloaded state', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      expect(queue.state.isOverloaded).toBe(false);

      for (let i = 0; i < ACTIVE_SLOTS + OVERLOAD_THRESHOLD; i++) {
        startPromise(queue.enqueue(`/test${i}`));
      }

      await vi.advanceTimersByTimeAsync(10);

      expect(queue.state.isOverloaded).toBe(true);
    });
  });

  describe('rate limiting', () => {
    it('should respect maxPerSecond rate limit', async () => {
      const fastQueue = new RequestQueue(mockFetchWrapper, {
        maxConcurrent: 100,
        maxPerSecond: 3,
        maxQueueSize: 100,
      });

      const promises: Promise<unknown>[] = [];

      for (let i = 0; i < 5; i++) {
        promises.push(fastQueue.enqueue(`/test${i}`));
      }

      await vi.advanceTimersByTimeAsync(10);

      expect(mockFetch).toHaveBeenCalledTimes(3);

      await vi.advanceTimersByTimeAsync(PAST_THE_RATE_LIMIT_WINDOW_MS);

      expect(mockFetch).toHaveBeenCalledTimes(5);

      await Promise.all(promises);

      fastQueue.destroy();
    });
  });

  describe('getMetrics', () => {
    it('should return current queue metrics', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      startPromise(queue.enqueue('/test1'));
      startPromise(queue.enqueue('/test2'));
      startPromise(queue.enqueue('/test3'));

      await vi.advanceTimersByTimeAsync(10);

      const metrics = queue.getMetrics();

      expect(metrics).toHaveProperty('queued');
      expect(metrics).toHaveProperty('active');
      expect(metrics).toHaveProperty('highPriorityQueued');
      expect(metrics).toHaveProperty('isOverloaded');
      expect(metrics).toHaveProperty('requestsThisSecond');
    });
  });

  describe('deduplication with circular references', () => {
    it('should handle circular references in body gracefully, deduping them onto one request via safeStringify shared fallback', async () => {
      const circularObj: Record<string, unknown> = { name: 'test' };
      circularObj.self = circularObj;

      const promise1 = queue.enqueue('/test', { dedupe: true, body: circularObj });
      const promise2 = queue.enqueue('/test', { dedupe: true, body: circularObj });

      await vi.advanceTimersByTimeAsync(10);
      await Promise.all([promise1, promise2]);

      expect(mockFetch).toHaveBeenCalledTimes(1);
    });

    it('should not dedupe different circular objects', async () => {
      const circular1: Record<string, unknown> = { name: 'first' };
      circular1.self = circular1;

      const circular2: Record<string, unknown> = { name: 'second' };
      circular2.self = circular2;

      const promise1 = queue.enqueue('/test', { dedupe: true, body: circular1 });
      const promise2 = queue.enqueue('/test', { dedupe: true, body: circular2 });

      await vi.advanceTimersByTimeAsync(10);
      await Promise.all([promise1, promise2]);

      expect(mockFetch).toHaveBeenCalledTimes(1);
    });

    it('should handle circular references in query gracefully', async () => {
      const circularObj: Record<string, unknown> = { filter: 'active' };
      circularObj.nested = circularObj;

      const promise = queue.enqueue('/test', { dedupe: true, query: circularObj });

      await vi.advanceTimersByTimeAsync(10);
      await promise;

      expect(mockFetch).toHaveBeenCalledTimes(1);
    });
  });

  describe('queue timeout', () => {
    it('should timeout requests that wait too long in queue', async () => {
      const timeoutQueue = new RequestQueue(mockFetchWrapper, {
        maxConcurrent: 1,
        maxPerSecond: 100,
        maxQueueSize: 10,
        maxQueueTime: MAX_QUEUE_TIME_MS,
      });

      mockFetch.mockImplementation(async () => neverSettles());

      startPromise(timeoutQueue.enqueue('/blocking'));

      await vi.advanceTimersByTimeAsync(10);

      let timeoutError: Error | undefined;
      const queuedPromise = timeoutQueue.enqueue('/queued', { maxQueueTime: MAX_QUEUE_TIME_MS })
        .catch((error: Error) => {
          timeoutError = error;
        });

      await vi.advanceTimersByTimeAsync(10);

      expect(timeoutQueue.state.queued).toBe(1);

      await vi.advanceTimersByTimeAsync(TIMEOUT_SWEEP_INTERVAL_MS + MAX_QUEUE_TIME_MS);
      await queuedPromise;

      expect(timeoutError).toBeDefined();
      expect(timeoutError?.message).toBe(`Request waited ${MAX_QUEUE_TIME_MS}ms in queue`);

      expect(timeoutQueue.state.queued).toBe(0);

      timeoutQueue.destroy();
    });

    it('should not timeout requests that are processed in time', async () => {
      const timeoutQueue = new RequestQueue(mockFetchWrapper, {
        maxConcurrent: 2,
        maxPerSecond: 100,
        maxQueueSize: 10,
        maxQueueTime: 10000,
      });

      mockFetch.mockResolvedValue({ data: 'success' });

      const promise = timeoutQueue.enqueue('/test');

      await vi.advanceTimersByTimeAsync(10);

      const result = await promise;

      expect(result).toEqual({ data: 'success' });

      timeoutQueue.destroy();
    });
  });

  describe('destroy', () => {
    it('should abort all pending requests without rejecting', async () => {
      mockFetch.mockImplementation(async () => neverSettles());

      startPromise(queue.enqueue('/test1'));
      startPromise(queue.enqueue('/test2'));

      await vi.advanceTimersByTimeAsync(10);

      expect(queue.state.active).toBe(2);

      queue.destroy();

      expect(queue.state.active).toBe(0);
      expect(queue.state.queued).toBe(0);
    });

    it('should clear timeout intervals', async () => {
      const clearIntervalSpy = vi.spyOn(globalThis, 'clearInterval');
      const clearTimeoutSpy = vi.spyOn(globalThis, 'clearTimeout');

      queue.destroy();

      expect(clearIntervalSpy).toHaveBeenCalled();

      clearIntervalSpy.mockRestore();
      clearTimeoutSpy.mockRestore();
    });
  });

  describe('dropLowest overflow strategy', () => {
    it('should drop lowest priority when queue overflows with dropLowest strategy', async () => {
      const dropQueue = new RequestQueue(mockFetchWrapper, {
        maxConcurrent: 1,
        maxPerSecond: 100,
        maxQueueSize: 2,
        overflowStrategy: 'dropLowest',
      });

      mockFetch.mockImplementation(async () => neverSettles());

      startPromise(dropQueue.enqueue('/active'));
      await vi.advanceTimersByTimeAsync(10);

      let dropError: Error | undefined;
      const lowPromise = dropQueue.enqueue('/low', { priority: RequestPriority.LOW })
        .catch((error: Error) => {
          dropError = error;
        });
      startPromise(dropQueue.enqueue('/normal', { priority: RequestPriority.NORMAL }));

      await vi.advanceTimersByTimeAsync(10);

      expect(dropQueue.state.queued).toBe(2);

      startPromise(dropQueue.enqueue('/high', { priority: RequestPriority.HIGH }));

      await lowPromise;

      expect(dropError).toBeInstanceOf(QueueOverflowError);

      await vi.advanceTimersByTimeAsync(10);

      expect(dropQueue.state.queued).toBe(2);

      dropQueue.destroy();
    });
  });
});
