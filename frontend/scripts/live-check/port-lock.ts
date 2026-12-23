import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { errorCode } from '../dev-instance/format';
import { resolveInstanceParent } from '../dev-instance/paths';
import { isAlive } from './processes';
import { readSession } from './store';

/**
 * Debugger ports are reserved with a lock file per port beside the instance dirs, which every
 * checkout on the machine shares. Electron binds its port only after the services have built,
 * minutes after the port was picked, so "free right now" alone lets two sessions pick the same one.
 */
interface PortLock {
  session: string;
  /** The live-check process that took the lock; the session's launcher keeps it alive after. */
  owner: number;
}

export function portLockFile(port: number): string {
  return path.join(resolveInstanceParent(), `.live-check-port-${port}.lock`);
}

function readLock(file: string): PortLock | undefined {
  try {
    const parsed: unknown = JSON.parse(fs.readFileSync(file, 'utf-8'));
    if (typeof parsed !== 'object' || parsed === null)
      return undefined;
    const session = Reflect.get(parsed, 'session');
    const owner = Reflect.get(parsed, 'owner');
    return typeof session === 'string' && typeof owner === 'number' ? { session, owner } : undefined;
  }
  catch {
    return undefined;
  }
}

/** A lock is live while the process that took it runs, or the launcher its session recorded. */
function isLive(lock: PortLock): boolean {
  if (isAlive(lock.owner))
    return true;
  const record = readSession(lock.session);
  return record !== undefined && isAlive(record.pid);
}

/** How old an unreadable lock must be before it counts as a crash leftover, not a write in flight. */
const UNREADABLE_GRACE_MS = 10_000;

function isOldUnreadable(file: string): boolean {
  try {
    return Date.now() - fs.statSync(file).mtimeMs > UNREADABLE_GRACE_MS;
  }
  catch {
    return true;
  }
}

function tryCreate(file: string, lock: PortLock): boolean {
  try {
    fs.writeFileSync(file, JSON.stringify(lock), { flag: 'wx' });
    return true;
  }
  catch (error) {
    if (errorCode(error) === 'EEXIST')
      return false;
    throw error;
  }
}

/**
 * Moves a stale lock out of the way. Renaming is atomic, so of two processes reclaiming the same
 * lock only one moves it; the other finds it gone, or finds a fresh lock and puts it back.
 */
function reclaim(file: string, stale: PortLock): void {
  const aside = `${file}.${process.pid}.stale`;
  try {
    fs.renameSync(file, aside);
  }
  catch {
    return;
  }
  const moved = readLock(aside);
  if (moved?.session !== stale.session || moved.owner !== stale.owner) {
    try {
      fs.linkSync(aside, file);
    }
    catch {
      // Someone already took the port again; their lock wins.
    }
  }
  fs.rmSync(aside, { force: true });
}

/**
 * Reserves `port` for `session`, or returns the session already holding it.
 *
 * @remarks
 * A lock whose owner and launcher are both gone is stale and is reclaimed.
 */
export function reservePort(port: number, session: string): { reserved: true } | { reserved: false; holder: string } {
  fs.mkdirSync(resolveInstanceParent(), { recursive: true });
  const file = portLockFile(port);
  const lock: PortLock = { session, owner: process.pid };
  for (let attempt = 0; attempt < 2; attempt++) {
    if (tryCreate(file, lock))
      return { reserved: true };
    const held = readLock(file);
    if (held && isLive(held))
      return { reserved: false, holder: held.session };
    if (held)
      reclaim(file, held);
    else if (isOldUnreadable(file))
      fs.rmSync(file, { force: true });
    else
      return { reserved: false, holder: 'unknown' };
  }
  return { reserved: false, holder: readLock(file)?.session ?? 'unknown' };
}

/** Releases `port` if `session` holds it. Returns the lock file when it was removed. */
export function releasePort(port: number, session: string): string | undefined {
  const file = portLockFile(port);
  if (readLock(file)?.session !== session)
    return undefined;
  fs.rmSync(file, { force: true });
  return file;
}
