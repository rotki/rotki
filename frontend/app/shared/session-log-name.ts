import fs from 'node:fs';
import path from 'node:path';

/** How many develop sessions of one log keep their files; older sessions are deleted at startup. */
const KEPT_LOG_SESSIONS = 20;

/** Colibri's log. A develop colibri stamps the name itself but leaves deleting old sessions to its launcher. */
export const COLIBRI_LOG_FILENAME = 'colibri.log';

function pad(value: number): string {
  return String(value).padStart(2, '0');
}

function escapeRegExp(text: string): string {
  return text.replace(/[$()*+.?[\\\]^{|}]/g, '\\$&');
}

/**
 * The name a development run writes a log under: `<YYYYMMDD_HHMMSS>_<filename>`, the session's
 * local start time, the same as core gives `rotkehlchen.log` outside production. Each session gets
 * its own file, so the frontend's logs line up with core's by name.
 */
export function sessionLogName(filename: string, startedAt: Date = new Date()): string {
  const date = `${startedAt.getFullYear()}${pad(startedAt.getMonth() + 1)}${pad(startedAt.getDate())}`;
  const time = `${pad(startedAt.getHours())}${pad(startedAt.getMinutes())}${pad(startedAt.getSeconds())}`;
  return `${date}_${time}_${filename}`;
}

/**
 * The session files of `filename` that fall outside the newest `keep` sessions. A session's
 * files are its log and the size rotations of it (`<stamp>_rotki_electron.2.log.gz`, or colibri's
 * `<stamp>_colibri.log.2`), so they go together. Names that are not a session of `filename` are never returned.
 */
export function staleSessionLogs(names: readonly string[], filename: string, keep: number): string[] {
  const extension = path.extname(filename);
  const stem = escapeRegExp(path.basename(filename, extension));
  const pattern = new RegExp(`^(\\d{8}_\\d{6})_${stem}(?:\\.\\d+)?${escapeRegExp(extension)}(?:\\.(?:gz|\\d+))?$`);

  const sessions = new Map<string, string[]>();
  for (const name of names) {
    const stamp = pattern.exec(name)?.[1];
    if (stamp)
      sessions.set(stamp, [...(sessions.get(stamp) ?? []), name]);
  }

  // The stamp sorts chronologically as text, so the newest sessions come first.
  const stamps = [...sessions.keys()].sort().reverse();
  return stamps.slice(keep).flatMap(stamp => sessions.get(stamp) ?? []);
}

/** Delete the files of every session of `filename` in `directory` beyond the newest `keep`. */
export function pruneSessionLogs(directory: string, filename: string, keep: number = KEPT_LOG_SESSIONS): void {
  try {
    for (const name of staleSessionLogs(fs.readdirSync(directory), filename, keep))
      fs.rmSync(path.join(directory, name), { force: true });
  }
  catch {
    // A folder we cannot list or clean only means old logs stay; logging itself must go on.
  }
}
