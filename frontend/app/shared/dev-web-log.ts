/*
 * The renderer, the Vite config and the dev launcher all import this module, so it stays free of
 * Node APIs, enums and imports: the renderer bundle cannot take node:fs, and Vite loads its config
 * with Node's own type stripping, which rejects enums and extensionless relative imports.
 */

/** The HMR event the renderer sends each log line on, for the dev server to write to `rotki_web.log`. */
export const DEV_WEB_LOG_EVENT = 'rotki:log';

/** The values of `LogLevel`, spelled out because this module cannot import the enum. */
const LEVELS = new Set(['critical', 'error', 'warning', 'info', 'debug', 'trace']);

export interface DevWebLogEntry {
  level: string;
  message: string;
}

export function isDevWebLogEntry(value: unknown): value is DevWebLogEntry {
  if (typeof value !== 'object' || value === null || !('level' in value) || !('message' in value))
    return false;
  const { level, message } = value;
  return typeof level === 'string' && LEVELS.has(level) && typeof message === 'string';
}
