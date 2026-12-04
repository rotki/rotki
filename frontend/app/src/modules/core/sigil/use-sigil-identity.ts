import { z } from 'zod';
import { logger } from '@/modules/core/common/logging/logging';
import { randomId } from '@/modules/core/common/random-id';

const INSTANCE_KEY = 'rotki.sigil.instance_id';
const CLIENT_KEY = 'rotki.sigil.client_ids';

const ClientIdCache = z.record(z.string(), z.string());

let instanceId: string | undefined;
let currentClientId: string | undefined;

/**
 * Stamped on every entry, not just the identify: upstream stores it per row, and a session covers
 * every account used on that machine that day, so a session-only link cannot tell them apart.
 */
export function getCurrentClientId(): string | undefined {
  return currentClientId;
}

export function setCurrentClientId(id: string): void {
  currentClientId = id;
}

export function clearCurrentClientId(): void {
  currentClientId = undefined;
}

export function createClientId(): string {
  return randomId();
}

/**
 * Storage can throw (private mode, a quota), in which case the value lives only in memory for this
 * session, which is enough to keep one session's events consistent.
 */
export function getInstanceId(): string {
  if (instanceId)
    return instanceId;

  try {
    const stored = localStorage.getItem(INSTANCE_KEY);
    if (stored) {
      instanceId = stored;
      return stored;
    }

    const minted = randomId();
    localStorage.setItem(INSTANCE_KEY, minted);
    instanceId = minted;
    return minted;
  }
  catch {
    logger.debug('[sigil] storage unavailable, using an in-memory value');
    instanceId ??= randomId();
    return instanceId;
  }
}

function readCache(): Record<string, string> {
  try {
    const raw = localStorage.getItem(CLIENT_KEY);
    if (!raw)
      return {};

    const parsed = ClientIdCache.safeParse(JSON.parse(raw));
    return parsed.success ? parsed.data : {};
  }
  catch {
    return {};
  }
}

/**
 * A fallback, never the source of truth: only read when the settings hold nothing. Keyed by
 * username so two accounts on one machine do not read each other's.
 */
export function readCachedClientId(username: string): string | undefined {
  if (!username)
    return undefined;

  return readCache()[username];
}

export function cacheClientId(username: string, id: string): void {
  if (!username)
    return;

  try {
    localStorage.setItem(CLIENT_KEY, JSON.stringify({ ...readCache(), [username]: id }));
  }
  catch {
    logger.debug('[sigil] storage unavailable, not caching');
  }
}

export function resetSigilIdentity(): void {
  instanceId = undefined;
  try {
    localStorage.removeItem(INSTANCE_KEY);
    localStorage.removeItem(CLIENT_KEY);
  }
  catch {
    logger.debug('[sigil] storage unavailable, nothing to clear');
  }
}
