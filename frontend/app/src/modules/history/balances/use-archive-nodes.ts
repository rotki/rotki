import { startPromise } from '@shared/utils';
import { useTimeoutFn, watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, onWatcherCleanup, readonly, type Ref, ref, shallowReadonly, shallowRef, toValue } from 'vue';
import { useEvmNodesApi } from '@/modules/settings/api/use-evm-nodes-api';

const RETRY_DELAY_MS = 30000;

interface ArchiveProbe {
  hasArchive: boolean;
  retryIn?: number;
}

interface UseArchiveNodesReturn {
  loading: Readonly<Ref<boolean>>;
  unavailable: Readonly<Ref<string[]>>;
  hasArchiveNode: (chain: MaybeRefOrGetter<string | undefined>) => ComputedRef<boolean>;
}

/**
 * Resolves which of the given EVM chains have an archive RPC node connected. The balance divergence
 * check queries on-chain balances at historical blocks, which the backend only serves when an
 * archive node is available (otherwise it returns 409). The panel uses this to guide the user
 * before running a query that would fail.
 */
export function useArchiveNodes(chains: MaybeRefOrGetter<string[]>): UseArchiveNodesReturn {
  const chainsWithArchiveNode = ref<string[]>([]);
  const loading = shallowRef<boolean>(false);
  const unavailable = ref<string[]>([]);

  async function probe(chain: string): Promise<ArchiveProbe> {
    const nodes = (await useEvmNodesApi(chain).fetchEvmNodes())
      .filter(node => node.active && (node.owned || node.weight > 0) && node.isArchive);
    const hasArchive = nodes.some(node => node.runtimeStatus !== 'cooling_down');
    if (hasArchive || nodes.length === 0)
      return { hasArchive };

    const retryIn = Math.min(...nodes.map(({ cooldownUntil }) => {
      const remaining = (cooldownUntil ?? 0) * 1000 - Date.now();
      return remaining > 0 ? remaining : RETRY_DELAY_MS;
    }));
    return { hasArchive, retryIn };
  }

  watchImmediate(() => toValue(chains), (list) => {
    let disposed = false;
    onWatcherCleanup(() => {
      disposed = true;
    });

    set(unavailable, []);
    set(chainsWithArchiveNode, []);
    set(loading, list.length > 0);

    async function monitor(chain: string): Promise<void> {
      const delay = shallowRef<number>(RETRY_DELAY_MS);
      const { start, stop } = useTimeoutFn(() => startPromise(refresh()), delay, { immediate: false });
      onWatcherCleanup(stop);

      async function refresh(): Promise<void> {
        const result = await probe(chain).catch((): ArchiveProbe => ({ hasArchive: false, retryIn: RETRY_DELAY_MS }));
        if (disposed)
          return;

        if (result.retryIn !== undefined) {
          if (!get(unavailable).includes(chain))
            set(unavailable, [...get(unavailable), chain]);
          set(delay, result.retryIn);
          start();
          return;
        }

        set(unavailable, get(unavailable).filter(item => item !== chain));
        if (result.hasArchive)
          set(chainsWithArchiveNode, [...get(chainsWithArchiveNode), chain]);
      }

      await refresh();
    }

    startPromise(Promise.all(list.map(monitor)).then(() => {
      if (!disposed)
        set(loading, false);
    }));
  });

  function hasArchiveNode(chain: MaybeRefOrGetter<string | undefined>): ComputedRef<boolean> {
    return computed<boolean>(() => {
      const value = toValue(chain);
      return !!value && get(chainsWithArchiveNode).includes(value);
    });
  }

  return {
    hasArchiveNode,
    loading: readonly(loading),
    unavailable: shallowReadonly(unavailable),
  };
}
