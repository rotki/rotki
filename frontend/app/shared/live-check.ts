/**
 * Decisions of the `live-check` dev CLI that need no file system or process access, kept here so
 * they run under the app's unit tests. The CLI itself lives in `frontend/scripts/live-check/`.
 */

export const LIVE_CHECK_MODES = ['web', 'electron'] as const;

export type LiveCheckMode = typeof LIVE_CHECK_MODES[number];

const NAME_PREFIX = 'lc-';

const NAME_PATTERN = /^lc-\d{8}-\d{6}-[\da-f]{4,}$/;

/** How many fresh names `pickFreshName` tries before giving up. */
const NAME_ATTEMPTS = 5;

function pad(value: number): string {
  return String(value).padStart(2, '0');
}

/** A new session name, `lc-<YYYYMMDD>-<HHMMSS>-<hex>`, which is also the instance name. */
export function generateSessionName(now: Date, randomHex: string): string {
  const date = `${now.getFullYear()}${pad(now.getMonth() + 1)}${pad(now.getDate())}`;
  const time = `${pad(now.getHours())}${pad(now.getMinutes())}${pad(now.getSeconds())}`;
  return `${NAME_PREFIX}${date}-${time}-${randomHex.toLowerCase()}`;
}

/** Whether `name` has the shape `generateSessionName` gives, so it can only be a live-check session. */
export function isSessionName(name: string): boolean {
  return NAME_PATTERN.test(name);
}

/**
 * The first generated name that no instance uses yet, or undefined.
 *
 * @remarks
 * An existing instance is never reused: `--no-seed` leaves an existing data dir as it is, so a
 * reused name would reopen whatever profiles an earlier run left there, and cleaning it up would
 * delete them.
 */
export function pickFreshName(generate: () => string, isTaken: (name: string) => boolean): string | undefined {
  for (let attempt = 0; attempt < NAME_ATTEMPTS; attempt++) {
    const name = generate();
    if (!isTaken(name))
      return name;
  }
  return undefined;
}

export interface SessionOwnership {
  /** The session name, which the launcher carries as `--instance <session>`. */
  session: string;
  /** The checkout the session was started from. */
  checkout: string;
  /** The command line of the process recorded as the session's launcher, if it is still running. */
  launcherArgs: string | undefined;
}

/**
 * Why the session must not be stopped from `checkout`, or undefined when it may.
 *
 * @remarks
 * A session belongs to the checkout that started it. A running launcher must still carry the
 * session name in its command line, or its pid was reused by an unrelated process that a signal
 * would hit instead. The name is the test, not the checkout path, because the launcher's command
 * line (the Node binary and a relative script path) need not contain the checkout at all.
 */
export function ownershipProblem(session: SessionOwnership, checkout: string): string | undefined {
  if (session.checkout !== checkout)
    return `the session was started from ${session.checkout}, not from ${checkout}`;
  if (session.launcherArgs !== undefined && !session.launcherArgs.split(/\s+/).includes(session.session))
    return 'its recorded launcher pid now belongs to another process';
  return undefined;
}

export interface LiveCheckPorts {
  dev: number;
  restApi: number;
  colibri: number;
  starlingProxy: number;
}

export interface LiveCheckUrls {
  /** The Vite dev server. In electron mode the window loads it; open it in a browser only for web mode. */
  app: string;
  /** Core, which answers `curl` without a session cookie. */
  core: string;
  /** starling's reverse proxy, the single origin the app itself talks to. */
  starling: string;
  colibri: string;
  /** Chrome DevTools Protocol endpoint of the electron window. */
  cdp?: string;
}

/**
 * The URLs a session reports.
 *
 * @remarks
 * Vite binds `localhost`, which can be IPv6 only, while the backend services bind `127.0.0.1`.
 */
export function serviceUrls(ports: LiveCheckPorts, debuggerPort?: number): LiveCheckUrls {
  return {
    app: `http://localhost:${ports.dev}/`,
    core: `http://127.0.0.1:${ports.restApi}`,
    starling: `http://127.0.0.1:${ports.starlingProxy}`,
    colibri: `http://127.0.0.1:${ports.colibri}`,
    ...(debuggerPort === undefined ? {} : { cdp: `http://127.0.0.1:${debuggerPort}` }),
  };
}

/** The slice of a log worth showing when a start fails: its last `lines` non-empty lines. */
export function logTail(text: string, lines: number): string[] {
  return text.split('\n').map(line => line.trimEnd()).filter(line => line.length > 0).slice(-lines);
}
