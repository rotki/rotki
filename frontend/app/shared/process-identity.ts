import { execFileSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import process from 'node:process';

/**
 * Env var naming a file where the process pool records each child it starts, one JSON line per
 * child. live-check sets it so it can still stop those children if the launcher itself died.
 */
export const CHILDREN_FILE_ENV = 'ROTKI_DEV_CHILDREN_FILE';

export interface RecordedChild {
  pid: number;
  name: string;
  /** When the process started, in a platform-specific form; compared only for equality. */
  startTime: string | undefined;
}

/**
 * When `pid` started, or undefined if it is not running or cannot be read.
 *
 * @remarks
 * A pid plus its start time identifies one process: a reused pid has a later start time. The
 * command line would not do, because `sh -c` can replace itself with the program it runs.
 */
function processStartTime(pid: number): string | undefined {
  try {
    const platform = os.platform();
    if (platform === 'linux') {
      // Field 22 of /proc/<pid>/stat; the fields after the `(comm)` are space separated.
      const stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf-8');
      return stat.slice(stat.lastIndexOf(')') + 2).split(' ')[19];
    }
    if (platform === 'win32') {
      return execFileSync(
        'powershell',
        ['-NoProfile', '-Command', `(Get-Process -Id ${pid}).StartTime.ToFileTimeUtc()`],
        { encoding: 'utf-8', windowsHide: true },
      ).trim() || undefined;
    }
    return execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)], { encoding: 'utf-8' }).trim() || undefined;
  }
  catch {
    return undefined;
  }
}

/** Appends `pid` to the children file named by {@link CHILDREN_FILE_ENV}, if one is set. */
export function recordChild(pid: number, name: string, file = process.env[CHILDREN_FILE_ENV]): void {
  if (!file)
    return;
  const child: RecordedChild = { pid, name, startTime: processStartTime(pid) };
  try {
    fs.appendFileSync(file, `${JSON.stringify(child)}\n`);
  }
  catch {
    // Recording is best effort: a missing record only means live-check cannot help after a crash.
  }
}

/** The children recorded in `file`; unreadable lines are skipped. */
export function readChildren(file: string): RecordedChild[] {
  if (!fs.existsSync(file))
    return [];
  const children: RecordedChild[] = [];
  for (const line of fs.readFileSync(file, 'utf-8').split('\n')) {
    if (line.trim() === '')
      continue;
    try {
      const parsed: unknown = JSON.parse(line);
      if (typeof parsed === 'object' && parsed !== null && typeof Reflect.get(parsed, 'pid') === 'number') {
        const startTime = Reflect.get(parsed, 'startTime');
        children.push({
          pid: Reflect.get(parsed, 'pid'),
          name: String(Reflect.get(parsed, 'name') ?? ''),
          startTime: typeof startTime === 'string' ? startTime : undefined,
        });
      }
    }
    catch {
      // A half-written last line from a crash.
    }
  }
  return children;
}

/** Whether `child` is still the process that was recorded, not a later one on a reused pid. */
export function isSameProcess(child: RecordedChild): boolean {
  return child.startTime !== undefined && processStartTime(child.pid) === child.startTime;
}
