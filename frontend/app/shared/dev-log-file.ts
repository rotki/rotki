import fs from 'node:fs';

/*
 * The Vite config imports this module, and Vite loads its config with Node's own type stripping:
 * keep it free of enums and of relative imports. The entry type below matches `DevWebLogEntry`
 * in dev-web-log.ts structurally, so neither module needs the other.
 */

/**
 * `pnpm dev:web` has no Electron to keep a `rotki_electron.log`, so its own side of the run goes
 * to this file instead, next to the backend's `rotkehlchen.log` and `colibri.log`: starling's
 * stderr (which carries core's and colibri's startup output) from the dev launcher, and the
 * renderer's logs from the Vite dev server. Both processes append, so the file reads like the
 * Electron one. The launcher names it per session, as core does its own (see `sessionLogName`).
 */
export const DEV_WEB_LOG_FILENAME = 'rotki_web.log';

/** The env var the dev launcher uses to hand this session's `rotki_web.log` to the Vite dev server. */
export const DEV_WEB_LOG_FILE_ENV = 'ROTKI_DEV_WEB_LOG_FILE';

interface DevWebLogLine {
  level: string;
  message: string;
}

function formatLine(entry: DevWebLogLine): string {
  return `${new Date().toISOString()} [${entry.level.toUpperCase()}]: ${entry.message}\n`;
}

/**
 * One append stream per file for the life of the process. The renderer logs at debug in dev, and
 * a synchronous open-write-close per line would stall the dev server's event loop in a burst.
 */
const streams = new Map<string, fs.WriteStream>();

function streamFor(file: string): fs.WriteStream {
  let stream = streams.get(file);
  if (!stream) {
    stream = fs.createWriteStream(file, { flags: 'a', encoding: 'utf8' });
    // Same as the Electron sink: a failing log write is dropped rather than crashing the run.
    stream.on('error', () => streams.delete(file));
    streams.set(file, stream);
  }
  return stream;
}

/**
 * Append one line in the `rotki_electron.log` format, `<ISO time> [LEVEL]: <message>`, through a
 * stream. For the Vite dev server, which keeps running until its process is killed.
 */
export function appendDevWebLog(file: string, entry: DevWebLogLine): void {
  streamFor(file).write(formatLine(entry));
}

/**
 * The same line written synchronously. For the dev launcher, whose shutdown ends in
 * `process.exit()`, which drops anything still queued on a stream: starling's lines about stopping
 * core and colibri would be lost exactly when a hang needs them.
 */
export function appendDevWebLogSync(file: string, entry: DevWebLogLine): void {
  try {
    fs.appendFileSync(file, formatLine(entry), { encoding: 'utf8' });
  }
  catch {
    // Same as the Electron sink: a failing log write is dropped rather than crashing the run.
  }
}
