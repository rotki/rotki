import { get } from '@vueuse/shared';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { useNftOpenCollection } from '@/modules/balances/nft/use-nft-open-collection';

type Query = Record<string, string>;

interface RouteHolder {
  route?: { value: { query: Query } };
  /** vue-router's position of the current history entry: a push moves it on. */
  position: number;
}

/**
 * The global `vue-router` mock has no `back` or history state, so the spec keeps its own route ref
 * and history position and lets a push move them the way the router would.
 */
const { back, held, push } = vi.hoisted(() => {
  const held: RouteHolder = { position: 0 };
  return {
    back: vi.fn<() => void>(),
    held,
    push: vi.fn(async ({ query }: { query: Query }): Promise<void> => {
      assert(held.route);
      held.position++;
      held.route.value = { query };
    }),
  };
});

vi.mock('vue-router', async () => {
  const { ref } = await vi.importActual<typeof import('vue')>('vue');
  held.route = ref({ query: {} });
  return {
    useRoute: (): unknown => ({
      get query(): Query {
        assert(held.route);
        return held.route.value.query;
      },
    }),
    useRouter: (): Record<string, unknown> => ({
      back,
      options: { history: { get state(): Record<string, unknown> { return { position: held.position }; } } },
      push,
    }),
  };
});

const COLLECTION = '0x00000000000000000000000000000000000000a1';

function setQuery(query: Query): void {
  assert(held.route);
  held.route.value = { query };
}

describe('useNftOpenCollection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    held.position = 0;
    setQuery({});
  });

  it('should read the open collection from the query', () => {
    setQuery({ collection: COLLECTION });

    expect(get(useNftOpenCollection().openCollection)).toBe(COLLECTION);
  });

  it('should push a history entry when a collection opens, keeping the rest of the query', async () => {
    setQuery({ page: '2' });
    const { open, openCollection } = useNftOpenCollection();

    await open(COLLECTION);

    expect(push).toHaveBeenCalledWith({ query: { collection: COLLECTION, page: '2' } });
    expect(get(openCollection)).toBe(COLLECTION);
  });

  it('should step back through history to leave a collection it opened', async () => {
    const { close, open } = useNftOpenCollection();
    await open(COLLECTION);
    push.mockClear();

    await close();

    expect(back).toHaveBeenCalledOnce();
    expect(push).not.toHaveBeenCalled();
  });

  it('should push the collections when the collection came from a link', async () => {
    setQuery({ collection: COLLECTION, page: '2' });
    const { close } = useNftOpenCollection();

    await close();

    expect(back).not.toHaveBeenCalled();
    expect(push).toHaveBeenCalledWith({ query: { page: '2' } });
  });

  it('should push the collections once another entry replaced the one it opened', async () => {
    const { close, open } = useNftOpenCollection();
    await open(COLLECTION);
    held.position++;

    await close();

    expect(back).not.toHaveBeenCalled();
    expect(push).toHaveBeenLastCalledWith({ query: {} });
  });
});
