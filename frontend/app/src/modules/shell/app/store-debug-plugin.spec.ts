import { createPinia, defineStore, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { createApp, nextTick, ref, shallowRef } from 'vue';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import { StoreStatePersistsPlugin } from './store-debug-plugin';

interface Currency {
  tickerSymbol: string;
}

/** Stands in for the currencies list: one object the app hands to stores and reads elsewhere too. */
const usd: Currency = { tickerSymbol: 'USD' };

const useSettingsLikeStore = defineStore('persist-spec', () => {
  const general = ref<{ mainCurrency: Currency }>({ mainCurrency: usd });
  return { general };
});

const useDatedStore = defineStore('persist-dates-spec', () => {
  const seen = shallowRef<{ at: Date }[]>([]);
  return { seen };
});

function activatePinia(): void {
  const pinia = createPinia();
  pinia.use(StoreStatePersistsPlugin);
  createApp({}).use(pinia);
  setActivePinia(pinia);
}

function createStore(): ReturnType<typeof useSettingsLikeStore> {
  activatePinia();
  return useSettingsLikeStore();
}

describe('storeStatePersistsPlugin', () => {
  beforeEach(() => {
    usd.tickerSymbol = 'USD';
    sessionStorage.clear();
    vi.stubEnv('VITE_PERSIST_STORE', 'true');
    vi.stubEnv('VITE_TEST', '');
  });

  afterEach(() => {
    vi.unstubAllEnvs();
  });

  it('should restore the persisted state of a store', () => {
    sessionStorage.setItem('pinia.store.persist-spec', JSON.stringify({ general: { mainCurrency: { tickerSymbol: 'EUR' } } }));

    const store = createStore();

    expect(store.general.mainCurrency.tickerSymbol).toBe('EUR');
  });

  it('should replace what the state held rather than write the persisted values into it', () => {
    sessionStorage.setItem('pinia.store.persist-spec', JSON.stringify({ general: { mainCurrency: { tickerSymbol: 'EUR' } } }));

    createStore();

    expect(usd.tickerSymbol).toBe('USD');
  });

  it('should restore a date as a date, so a reload does not hand its readers a string', async () => {
    const at = new Date('2026-10-21T10:00:00Z');
    activatePinia();
    useDatedStore().seen = [{ at }];
    await nextTick();

    activatePinia();
    const [restored] = useDatedStore().seen;

    expect(restored.at).toBeInstanceOf(Date);
    expect(restored.at.getTime()).toBe(at.getTime());
  });

  it('should keep the historical price cache out of session storage', async () => {
    const key = 'pinia.store.statistics/price-series';
    sessionStorage.setItem(key, JSON.stringify({ prices: { BTC: [] } }));
    activatePinia();
    const cache = defineStore('statistics/price-series', () => ({ prices: ref<Record<string, number[]>>({}) }))();
    expect(cache.prices).toEqual({});
    cache.prices = { ETH: [42] };
    await nextTick();
    expect(sessionStorage.getItem(key)).toBeNull();
  });

  it('should not restore a login, so a reload resumes it through the unlock as in production', () => {
    sessionStorage.setItem('pinia.store.session/auth', JSON.stringify({ logged: true, username: 'alice' }));
    createStore();

    const auth = useSessionAuthStore();

    expect(auth.logged).toBe(false);
    expect(sessionStorage.getItem('pinia.store.session/auth')).toBeNull();
  });
});
