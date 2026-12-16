import type { useHistoryEventsApi } from '@/modules/history/api/events/use-history-events-api';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount } from '@vue/test-utils';
import { get } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import { useHistoryEventCounterpartyMappings } from '@/modules/history/events/mapping/use-history-event-counterparty-mappings';

vi.mock('@/modules/history/api/events/use-history-events-api', () => ({
  useHistoryEventsApi: (): ReturnType<typeof useHistoryEventsApi> => createMock<ReturnType<typeof useHistoryEventsApi>>({
    getHistoryEventCounterpartiesData: async () => Promise.resolve([
      { identifier: 'aave-v3', image: 'aave.svg', label: 'AAVE v3' },
    ]),
  }),
}));

async function mountMappings(): Promise<ReturnType<typeof useHistoryEventCounterpartyMappings>> {
  let result: ReturnType<typeof useHistoryEventCounterpartyMappings> | undefined;
  mount(defineComponent({
    setup() {
      result = useHistoryEventCounterpartyMappings();
      return (): null => null;
    },
  }));
  await flushPromises();
  return result!;
}

describe('useHistoryEventCounterpartyMappings', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should name the HyperCore balance bucket without offering it as a counterparty', async () => {
    const { counterparties, getBaseCounterpartyData, getCounterpartyData } = await mountMappings();

    expect(getBaseCounterpartyData('bucket_hypercore')?.label).toBe('HyperCore');
    expect(get(getCounterpartyData('bucket_hypercore'))).toMatchObject({ image: 'hyperliquid.svg', label: 'HyperCore' });
    expect(get(counterparties)).toStrictEqual(['aave-v3']);
  });

  it('should still resolve decoded counterparties and mark unknown ones', async () => {
    const { getBaseCounterpartyData, getCounterpartyData } = await mountMappings();

    expect(getBaseCounterpartyData('aave-v3')?.label).toBe('AAVE v3');
    expect(getBaseCounterpartyData('unknown')).toBeUndefined();
    expect(get(getCounterpartyData('unknown')).color).toBe('error');
  });
});
