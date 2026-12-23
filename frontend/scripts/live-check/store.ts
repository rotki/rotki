import fs from 'node:fs';
import path from 'node:path';
import { z } from 'zod/v4';
import { LIVE_CHECK_MODES } from '../../app/shared/live-check';
import { atomicWriteJson } from '../dev-instance/atomic-json';
import { resolveInstanceParent } from '../dev-instance/paths';

/**
 * Where a session keeps its record and its managed env block: plain files beside the instance
 * dirs, named `.live-check-<session>.*`.
 *
 * @remarks
 * Files, not a directory, because `dev:web --list`, `--prune` and `--clean-all` walk every
 * directory there as an instance. They also stay out of the instance dir itself, which must be
 * empty when `start-dev.ts` first sees it or `--seed` skips seeding.
 */
const FILE_PREFIX = '.live-check-';

const SessionRecordSchema = z.object({
  version: z.literal(1),
  session: z.string(),
  mode: z.enum(LIVE_CHECK_MODES),
  checkout: z.string(),
  pid: z.number().int().positive(),
  startedAt: z.string(),
  launcherLog: z.string(),
  debuggerPort: z.number().int().optional(),
  slot: z.number().int().optional(),
  isolatedUserData: z.string().optional(),
});

export type SessionRecord = z.infer<typeof SessionRecordSchema>;

export function sessionFile(session: string): string {
  return path.join(resolveInstanceParent(), `${FILE_PREFIX}${session}.json`);
}

export function managedEnvFile(session: string): string {
  return path.join(resolveInstanceParent(), `${FILE_PREFIX}${session}.env`);
}

/** Where the session's process pool records the children it starts. */
export function childrenFile(session: string): string {
  return path.join(resolveInstanceParent(), `${FILE_PREFIX}${session}.children.jsonl`);
}

export function writeSession(record: SessionRecord): void {
  fs.mkdirSync(resolveInstanceParent(), { recursive: true });
  atomicWriteJson(sessionFile(record.session), record);
}

export function readSession(session: string): SessionRecord | undefined {
  const file = sessionFile(session);
  if (!fs.existsSync(file))
    return undefined;
  const parsed = SessionRecordSchema.safeParse(JSON.parse(fs.readFileSync(file, 'utf-8')));
  return parsed.success ? parsed.data : undefined;
}

export function listSessionNames(): string[] {
  const parent = resolveInstanceParent();
  if (!fs.existsSync(parent))
    return [];
  return fs.readdirSync(parent)
    .filter(entry => entry.startsWith(FILE_PREFIX) && entry.endsWith('.json'))
    .map(entry => entry.slice(FILE_PREFIX.length, -'.json'.length))
    .sort();
}

/** Removes the session's own files. The instance dir is removed separately, by `cleanInstance`. */
export function removeSessionFiles(session: string): string[] {
  const removed: string[] = [];
  for (const file of [managedEnvFile(session), childrenFile(session), sessionFile(session)]) {
    if (fs.existsSync(file)) {
      fs.rmSync(file, { force: true });
      removed.push(file);
    }
  }
  return removed;
}
