import { get } from '@vueuse/shared';
import { assert, describe, expect, it, onTestFinished } from 'vitest';
import { useRoute, useRouter } from 'vue-router';
import { liveSessionSignal } from '@/modules/core/session/session-lifecycle';

describe('backend request isolation', () => {
  it('should abort pending session requests when the test ends', () => {
    const signal = liveSessionSignal();
    assert(signal);
    expect(signal.aborted).toBe(false);

    onTestFinished(() => {
      expect(signal.aborted).toBe(true);
    });
  });
});

describe('the global vue-router mock', () => {
  it.each(['push', 'replace'] as const)('should expose %s and write the query back to the route', async (method) => {
    const router = useRouter();
    const route = useRoute();

    await router[method]({ query: { add: 'true' } });

    expect(get(route).query).toStrictEqual({ add: 'true' });
  });
});
