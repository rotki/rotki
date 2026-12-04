import { logger } from '@/modules/core/common/logging/logging';
import { randomId } from '@/modules/core/common/random-id';

/** The backend lists and hands out an async task only to the client whose header spawned it. */
export const CLIENT_ID_HEADER = 'X-Rotki-Client-Id';

const CLIENT_ID_STORAGE_KEY = 'rotki.client-id';

let clientId: string | undefined;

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
    clientId = sessionStorage.getItem(CLIENT_ID_STORAGE_KEY) ?? randomId();
    sessionStorage.setItem(CLIENT_ID_STORAGE_KEY, clientId);
  }
  catch (error: unknown) {
    logger.debug('client id kept in memory, session storage unavailable', error);
    clientId ??= randomId();
  }
  return clientId;
}
