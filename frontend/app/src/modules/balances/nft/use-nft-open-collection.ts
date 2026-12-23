import { get, set } from '@vueuse/shared';
import { omit } from 'es-toolkit';
import { computed, type ComputedRef, shallowRef } from 'vue';
import { useRoute, useRouter } from 'vue-router';
import { firstQueryValue } from '@/modules/core/table/route';
import { historyPosition } from '@/modules/shell/layout/history-position';

const COLLECTION_KEY = 'collection';

interface UseNftOpenCollectionReturn {
  /** The contract of the collection that is open, if any. */
  openCollection: ComputedRef<string | undefined>;
  /** Opens a collection on a new history entry. */
  open: (address: string) => Promise<void>;
  /** Goes back to all collections. */
  close: () => Promise<void>;
}

/**
 * The open collection lives in the route, so that Back returns to the collections and a link can open one.
 *
 * @remarks
 * Leaving a collection this gallery opened steps back through history rather than pushing, so the
 * collections come back at the offset they were left at. A collection reached through a link has no
 * such entry behind it, so leaving it pushes the collections instead.
 */
export function useNftOpenCollection(): UseNftOpenCollectionReturn {
  const route = useRoute();
  const router = useRouter();
  const pushedAt = shallowRef<number>();

  const openCollection = computed<string | undefined>(() => firstQueryValue(route.query[COLLECTION_KEY]) || undefined);

  async function open(address: string): Promise<void> {
    await router.push({ query: { ...route.query, [COLLECTION_KEY]: address } });
    set(pushedAt, historyPosition(router));
  }

  async function close(): Promise<void> {
    const ownEntry = get(pushedAt);
    set(pushedAt, undefined);
    if (ownEntry !== undefined && ownEntry === historyPosition(router)) {
      router.back();
      return;
    }
    await router.push({ query: omit(route.query, [COLLECTION_KEY]) });
  }

  return {
    close,
    open,
    openCollection,
  };
}
