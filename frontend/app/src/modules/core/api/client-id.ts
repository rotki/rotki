import { logger } from '@/modules/core/common/logging/logging';

/** The backend lists and hands out an async task only to the client whose header spawned it. */
export const CLIENT_ID_HEADER = 'X-Rotki-Client-Id';

const CLIENT_ID_STORAGE_KEY = 'rotki.client-id';

let clientId: string | undefined;

/**
 * 128 random bits as hex.
 *
 * @remarks
 * Not `crypto.randomUUID()`: that only exists in a secure context, and a Docker instance opened over
 * plain http on a LAN address is not one. `getRandomValues` works in every context.
 */
function createClientId(): string {
  return Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join('');
}

/**
 * This window's client id, kept in `sessionStorage` so it survives a reload of the window while
 * staying distinct from every other tab.
 *
 * @remarks
 * When storage is unavailable (blocked site data, a private window) the id lives in memory for
 * the page's lifetime, so a reload starts over with a new one.
 */
export function getClientId(): string {
  if (clientId)
    return clientId;

  try {
    clientId = sessionStorage.getItem(CLIENT_ID_STORAGE_KEY) ?? undefined;
    if (!clientId) {
      clientId = createClientId();
      sessionStorage.setItem(CLIENT_ID_STORAGE_KEY, clientId);
    }
  }
  catch (error: unknown) {
    logger.debug('client id kept in memory, session storage unavailable', error);
    clientId ??= createClientId();
  }
  return clientId;
}
