import { withSetup } from '@test/utils/with-setup';
import { flushPromises } from '@vue/test-utils';
import { get, set } from '@vueuse/core';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { useArchiveNodes } from '@/modules/history/balances/use-archive-nodes';

const nodesByChain: Record<string, { active?: boolean; cooldownUntil?: number; isArchive?: boolean; runtimeStatus?: string }[]> = {};

vi.mock('@/modules/settings/api/use-evm-nodes-api', () => ({
  useEvmNodesApi: (chain: string): object => ({
    fetchEvmNodes: async (): Promise<{ active: boolean; isArchive?: boolean; weight: number }[]> => {
      if (chain === 'fail' && nodesByChain.fail.length === 0)
        throw new Error('network');
      return (nodesByChain[chain] ?? []).map(node => ({ active: true, weight: 1, ...node }));
    },
  }),
}));

describe('useArchiveNodes', () => {
  beforeEach(() => {
    nodesByChain.eth = [{ isArchive: false }, { isArchive: true }];
    nodesByChain.fail = [];
    nodesByChain.optimism = [{ isArchive: false }];
  });

  it('should flag only chains that have a connected archive node', async () => {
    const { hasArchiveNode, loading } = useArchiveNodes(ref(['eth', 'optimism']));
    await flushPromises();

    expect(get(loading)).toBe(false);
    expect(get(hasArchiveNode('eth'))).toBe(true);
    expect(get(hasArchiveNode('optimism'))).toBe(false);
    expect(get(hasArchiveNode(undefined))).toBe(false);
  });

  it.each(['eth', 'fail'])('should recover from cooldown or failed discovery on %s without changing chains', async (chain) => {
    vi.useFakeTimers();
    try {
      nodesByChain.eth = [{ cooldownUntil: Math.floor(Date.now() / 1000) + 5, isArchive: true, runtimeStatus: 'cooling_down' }];
      const chains = ref<string[]>([chain]);
      const { hasArchiveNode, unavailable } = useArchiveNodes(chains);
      await flushPromises();
      expect(get(unavailable)).toEqual([chain]);
      nodesByChain[chain] = [{ isArchive: true }];
      await vi.advanceTimersByTimeAsync(chain === 'eth' ? 5000 : 30000);
      expect(get(hasArchiveNode(chain))).toBe(true);
      expect(get(unavailable)).toEqual([]);
    }
    finally {
      vi.useRealTimers();
    }
  });

  it('should distinguish a rate-limited archive from disabled and regular nodes', async () => {
    nodesByChain.eth = [{ active: false, isArchive: true }, { isArchive: true, runtimeStatus: 'cooling_down' }];
    const { result: { hasArchiveNode, unavailable } } = withSetup(() => useArchiveNodes(ref(['eth', 'optimism'])));
    await flushPromises();
    expect(get(hasArchiveNode('eth'))).toBe(false);
    expect(get(unavailable)).toEqual(['eth']);
  });

  it('should show missing archive guidance when a regular node and an unconnected node are configured', async () => {
    nodesByChain.eth = [{ isArchive: false }, {}];
    const { hasArchiveNode, unavailable } = useArchiveNodes(ref(['eth']));
    await flushPromises();
    expect(get(hasArchiveNode('eth'))).toBe(false);
    expect(get(unavailable)).toEqual([]);
  });

  it('should treat a failed node lookup as no archive node', async () => {
    const { result: { hasArchiveNode } } = withSetup(() => useArchiveNodes(ref(['fail'])));
    await flushPromises();

    expect(get(hasArchiveNode('fail'))).toBe(false);
  });

  it('should ignore a late response after the selection is cleared', async () => {
    const chains = ref<string[]>(['eth']);
    const { hasArchiveNode, loading } = useArchiveNodes(chains);
    expect(get(loading)).toBe(true);
    set(chains, []);
    await flushPromises();
    expect(get(loading)).toBe(false);
    expect(get(hasArchiveNode('eth'))).toBe(false);
  });

  it('should re-resolve when the chain list changes', async () => {
    const chains = ref<string[]>([]);
    const { hasArchiveNode } = useArchiveNodes(chains);
    await flushPromises();

    expect(get(hasArchiveNode('eth'))).toBe(false);

    set(chains, ['eth']);
    await flushPromises();

    expect(get(hasArchiveNode('eth'))).toBe(true);
  });
});
