import { get, set } from '@vueuse/shared';
import { describe, expect, it } from 'vitest';
import { computed, nextTick, ref } from 'vue';
import { useHeldRowOrder } from '@/modules/dashboard/use-held-row-order';

interface Row { asset: string; value: number }

function setup(initial: Row[], hold: boolean): {
  holding: ReturnType<typeof ref<boolean>>;
  rows: ReturnType<typeof ref<Row[]>>;
  search: ReturnType<typeof ref<string>>;
  order: () => string[];
} {
  const rows = ref<Row[]>(initial);
  const holding = ref<boolean>(hold);
  const search = ref<string>('');
  // the live order: highest value first, like the dashboard table's default sort
  const live = computed<Row[]>(() => [...get(rows)].sort((a, b) => b.value - a.value));
  const held = useHeldRowOrder({ holding, key: row => row.asset, resortOn: [search], rows: live });
  return { holding, order: (): string[] => get(held).map(row => row.asset), rows, search };
}

const row = (asset: string, value: number): Row => ({ asset, value });

describe('useHeldRowOrder', () => {
  it('should follow the live order when not holding', async () => {
    const { order, rows } = setup([row('A', 1), row('B', 2)], false);
    expect(order()).toEqual(['B', 'A']);

    set(rows, [row('A', 3), row('B', 2)]);
    await nextTick();

    expect(order()).toEqual(['A', 'B']);
  });

  it('should keep rows in place while values change during a hold', async () => {
    const { order, rows } = setup([row('A', 1), row('B', 2)], true);
    expect(order()).toEqual(['B', 'A']);

    set(rows, [row('A', 3), row('B', 2)]);
    await nextTick();

    expect(order()).toEqual(['B', 'A']);
  });

  it('should keep every row in live order within a repeated asset key during a hold', async () => {
    const rows = ref<Row[]>([row('A', 10), row('B', 5)]);
    const held = useHeldRowOrder({ holding: true, key: item => item.asset, resortOn: [], rows });

    set(rows, [row('B', 50), row('A', 30), row('A', 10)]);
    await nextTick();
    expect(get(held)).toEqual([row('A', 30), row('A', 10), row('B', 50)]);
  });

  it('should re-sort once when the hold ends', async () => {
    const { holding, order, rows } = setup([row('A', 1), row('B', 2)], true);
    set(rows, [row('A', 3), row('B', 2)]);
    await nextTick();

    set(holding, false);
    await nextTick();

    expect(order()).toEqual(['A', 'B']);
  });

  it('should add rows that arrive during a hold at the bottom, and keep them there', async () => {
    const { order, rows } = setup([row('A', 1)], true);

    set(rows, [row('A', 1), row('B', 5), row('C', 3)]);
    await nextTick();
    expect(order()).toEqual(['A', 'B', 'C']);

    set(rows, [row('A', 1), row('B', 5), row('C', 9)]);
    await nextTick();
    expect(order()).toEqual(['A', 'B', 'C']);
  });

  it('should fill an empty table in arrival order during the first load', async () => {
    const { holding, order, rows } = setup([], true);

    set(rows, [row('DAI', 5), row('ETH', 3)]);
    await nextTick();
    set(rows, [row('DAI', 5), row('ETH', 7), row('BTC', 9)]);
    await nextTick();
    expect(order()).toEqual(['DAI', 'ETH', 'BTC']);

    set(holding, false);
    await nextTick();
    expect(order()).toEqual(['BTC', 'ETH', 'DAI']);
  });

  it('should drop a row that leaves during a hold without moving the rest', async () => {
    const { order, rows } = setup([row('A', 3), row('B', 2), row('C', 1)], true);

    set(rows, [row('A', 3), row('C', 1)]);
    await nextTick();

    expect(order()).toEqual(['A', 'C']);
  });

  it('should apply a user re-sort at once and hold from there', async () => {
    const { order, rows, search } = setup([row('A', 1), row('B', 2)], true);
    set(rows, [row('A', 3), row('B', 2)]);
    await nextTick();
    expect(order()).toEqual(['B', 'A']);

    set(search, 'x');
    await nextTick();
    expect(order()).toEqual(['A', 'B']);

    set(rows, [row('A', 1), row('B', 2)]);
    await nextTick();
    expect(order()).toEqual(['A', 'B']);
  });
});
