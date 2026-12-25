import { watchImmediate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, type ComputedRef, type MaybeRefOrGetter, readonly, type Ref, ref, shallowReadonly, shallowRef, toValue } from 'vue';
import { useEvmNodesApi } from '@/modules/settings/api/use-evm-nodes-api';

interface ArchiveProbe {
  chain: string;
  hasArchive: boolean;
  pending: boolean;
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
  let request = 0;

  async function refresh(list: string[]): Promise<void> {
    const current = ++request;
    set(unavailable, []);
    if (list.length === 0) {
      set(loading, false);
      set(chainsWithArchiveNode, []);
      return;
    }

    set(loading, true);
    try {
      const results = await Promise.allSettled(
        list.map(async (chain): Promise<ArchiveProbe> => {
          const nodes = (await useEvmNodesApi(chain).fetchEvmNodes()).filter(node => node.active && (node.owned || node.weight > 0));
          return {
            chain,
            hasArchive: nodes.some(node => node.isArchive && node.runtimeStatus !== 'cooling_down'),
            pending: nodes.some(node => node.isArchive === undefined || (node.isArchive && node.runtimeStatus === 'cooling_down')),
          };
        }),
      );
      if (current !== request)
        return;

      set(unavailable, list.filter((_, index) => {
        const result = results[index];
        return result.status === 'rejected' || (result.value.pending && !result.value.hasArchive);
      }));
      set(chainsWithArchiveNode, results
        .filter((result): result is PromiseFulfilledResult<ArchiveProbe> =>
          result.status === 'fulfilled' && result.value.hasArchive)
        .map(result => result.value.chain));
    }
    finally {
      if (current === request)
        set(loading, false);
    }
  }

  function hasArchiveNode(chain: MaybeRefOrGetter<string | undefined>): ComputedRef<boolean> {
    return computed<boolean>(() => {
      const value = toValue(chain);
      return !!value && get(chainsWithArchiveNode).includes(value);
    });
  }

  watchImmediate(() => toValue(chains), refresh);

  return {
    hasArchiveNode,
    loading: readonly(loading),
    unavailable: shallowReadonly(unavailable),
  };
}
