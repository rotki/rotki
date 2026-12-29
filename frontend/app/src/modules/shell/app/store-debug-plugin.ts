import type { PiniaPluginContext } from 'pinia';
import { BigNumber, bigNumberify } from '@rotki/common';
import { logger } from '@/modules/core/common/logging/logging';

const PREFIX = 'pinia.store.';

function convert(data: any): any {
  if (Array.isArray(data))
    return data.map(entry => convert(entry));

  if (data instanceof Date)
    return { __type: 'Date', value: data.toISOString() };

  if (!isObject(data))
    return data;

  if (data instanceof BigNumber)
    return `bn::${data.toString()}`;

  if (data instanceof Set)
    return { __type: 'Set', values: Array.from(data).map(item => convert(item)) };

  if (data instanceof Map)
    return { __type: 'Map', entries: Array.from(data.entries()).map(([k, v]) => [convert(k), convert(v)]) };

  const converted: Record<string, any> = {};
  Object.keys(data).map((key) => {
    const datum = data[key];
    converted[key] = convert(datum);
    return key;
  });

  return converted;
}

function isObject(data: any): boolean {
  return (
    typeof data === 'object'
    && data !== null
    && !(data instanceof RegExp)
    && !(data instanceof Error)
    && !(data instanceof Date)
  );
}

const storage = sessionStorage;

function getState(key: string): any {
  const items = storage.getItem(PREFIX + key);
  if (!items)
    return null;

  return JSON.parse(items, (_, value) => {
    if (typeof value === 'string' && value.startsWith('bn::'))
      return bigNumberify(value.replace('bn::', ''));

    if (isObject(value) && value.__type === 'Set')
      return new Set(value.values);

    if (isObject(value) && value.__type === 'Map')
      return new Map(value.entries);

    if (isObject(value) && value.__type === 'Date')
      return new Date(value.value);

    return value;
  });
}

function setState(key: string, state: any): void {
  storage.setItem(PREFIX + key, JSON.stringify(convert(state)));
}

/**
 * Puts a persisted state back into its store, one top-level key at a time.
 *
 * @remarks
 * Not `$patch` with the object: Pinia deep-merges an object patch into the live state, and it
 * treats a class instance as a plain object, so it writes the persisted fields into whatever the
 * state holds, shared instances included, such as the settings store's `Currency` from the
 * currencies list. Assigning each key replaces the value instead.
 */
function restoreState(store: PiniaPluginContext['store'], persisted: Record<string, unknown>): void {
  store.$patch((state) => {
    Object.assign(state, persisted);
  });
}

/**
 * Stores whose state a reload must not restore.
 *
 * @remarks
 * The login is one of them: a reload gets it back the way a production build does, through the
 * resume every load runs once the backend is reachable, and only that unlock begins a session.
 * The daily price cache for a long portfolio history can exceed session storage on its own.
 */
const UNPERSISTED_STORES: ReadonlySet<string> = new Set(['session/auth', 'statistics/price-series']);

function shouldPersistStore(): any {
  const debugSettings = window.interop?.debugSettings?.();
  const menuEnabled = debugSettings?.persistStore;
  const envEnabled = import.meta.env.VITE_PERSIST_STORE;
  const isTest = import.meta.env.VITE_TEST;
  return (menuEnabled ?? envEnabled) && !isTest;
}

export function StoreStatePersistsPlugin(context: PiniaPluginContext): void {
  const persistStore = shouldPersistStore();

  const { store } = context;
  const storeId = store.$id;

  if (!persistStore || UNPERSISTED_STORES.has(storeId)) {
    storage.removeItem(PREFIX + storeId);
    return undefined;
  }

  try {
    const fromStorage = getState(storeId);
    if (fromStorage) {
      // Ensures that components reload properly.
      if (storeId === 'session/premium') {
        fromStorage.componentsLoaded = false;
        fromStorage.componentsReady = false;
      }
      restoreState(store, fromStorage);
    }
  }
  catch (error) {
    logger.error(error);
  }

  store.$subscribe((_, state) => {
    try {
      setState(storeId, state);
    }
    catch (error) {
      logger.error(error);
    }
  }, { detached: true });
}
