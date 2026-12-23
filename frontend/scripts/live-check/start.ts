import { randomBytes } from 'node:crypto';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import process from 'node:process';
import { setTimeout as sleep } from 'node:timers/promises';
import {
  generateSessionName,
  type LiveCheckMode,
  type LiveCheckUrls,
  logTail,
  pickFreshName,
  serviceUrls,
} from '../../app/shared/live-check';
import { CHILDREN_FILE_ENV } from '../../app/shared/process-identity';
import { errorMessage } from '../dev-instance/format';
import { resolveInstanceDir } from '../dev-instance/paths';
import { MAX_PORT, portsForSlot, withRegistryLock } from '../dev-instance/port-registry';
import { readMetadata } from '../dev-instance/sidecar';
import { releasePort, reservePort } from './port-lock';
import { isAlive, isPortFree, spawnLauncher } from './processes';
import { stopRecordedSession, stopSession } from './stop';
import { childrenFile, listSessionNames, managedEnvFile, readSession, sessionFile, type SessionRecord, writeSession } from './store';

/** Electron's CDP port is picked here: below the instance block at 13000 and away from 9229. */
const DEBUGGER_PORT_RANGE = [9300, 9399] as const;

const POLL_MS = 1000;

const REQUEST_TIMEOUT_MS = 2000;

/** Env a parent shell may export that would point the launcher at another instance. */
const INHERITED_INSTANCE_KEYS = ['INSTANCE_NAME', 'INSTANCE_PORT_SLOT', 'DEBUGGER_PORT'] as const;

export interface StartOptions {
  mode: LiveCheckMode;
  seed: boolean;
  timeoutMinutes: number;
  debuggerPort?: number;
  isolateUserData: boolean;
}

export interface StartResult {
  session: string;
  mode: LiveCheckMode;
  pid: number;
  instance: { name: string; slot: number; dir: string; seeded: boolean };
  urls: LiveCheckUrls;
  logs: { launcher: string; services: string };
  userData: string;
  stop: string;
}

/**
 * Whether the CDP endpoint is this session's Electron: one of its pages is this session's app.
 * Any Electron answers `/json/version`, so that alone could hand the caller another session.
 */
async function cdpServesApp(cdpUrl: string, appUrl: string): Promise<boolean> {
  try {
    const response = await fetch(`${cdpUrl}/json/list`, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
    if (!response.ok)
      return false;
    const targets: unknown = await response.json();
    return Array.isArray(targets) && targets.some((target: unknown) => {
      const url = typeof target === 'object' && target !== null ? Reflect.get(target, 'url') : undefined;
      return typeof url === 'string' && url.startsWith(appUrl);
    });
  }
  catch {
    return false;
  }
}

async function answers(url: string): Promise<boolean> {
  try {
    const response = await fetch(url, { signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS) });
    return response.ok;
  }
  catch {
    return false;
  }
}

function launcherFailure(record: SessionRecord, reason: string): Error {
  const log = fs.existsSync(record.launcherLog) ? fs.readFileSync(record.launcherLog, 'utf-8') : '';
  return new Error([reason, `last lines of ${record.launcherLog}:`, ...logTail(log, 25).map(line => `  ${line}`)].join('\n'));
}

async function waitForSlot(record: SessionRecord, deadline: number): Promise<number> {
  const dir = resolveInstanceDir(record.session);
  while (Date.now() < deadline) {
    const slot = readMetadata(dir)?.portSlot;
    if (slot !== undefined)
      return slot;
    if (!isAlive(record.pid))
      throw launcherFailure(record, 'the launcher exited before claiming an instance slot');
    await sleep(POLL_MS);
  }
  throw launcherFailure(record, 'timed out waiting for the instance slot');
}

async function waitForServices(record: SessionRecord, urls: LiveCheckUrls, deadline: number): Promise<void> {
  const checks = [`${urls.core}/api/1/ping`, `${urls.starling}/api/1/ping`, `${urls.colibri}/health`, urls.app];
  const cdpCheck = urls.cdp ? `${urls.cdp}/json/list` : undefined;
  if (cdpCheck)
    checks.push(cdpCheck);
  const probe = async (url: string): Promise<boolean> => url === cdpCheck && urls.cdp
    ? cdpServesApp(urls.cdp, urls.app)
    : answers(url);
  let pending = checks;
  while (Date.now() < deadline) {
    const results = await Promise.all(pending.map(probe));
    pending = pending.filter((_, index) => !results[index]);
    if (pending.length === 0)
      return;
    if (!isAlive(record.pid))
      throw launcherFailure(record, 'the launcher exited before every service answered');
    await sleep(POLL_MS);
  }
  throw launcherFailure(record, `timed out waiting for ${pending.join(', ')}`);
}

function freshSessionName(): string {
  const name = pickFreshName(
    () => generateSessionName(new Date(), randomBytes(3).toString('hex')),
    candidate => fs.existsSync(resolveInstanceDir(candidate)) || fs.existsSync(sessionFile(candidate)),
  );
  if (!name)
    throw new Error('could not find an unused session name; check the instances folder for leftovers');
  return name;
}

/**
 * Picks and reserves the session's CDP port. The reservation is what keeps two sessions, from
 * this checkout or another, off the same port while their Electron has not bound it yet.
 */
async function reserveRequestedPort(port: number, session: string): Promise<number> {
  if (!Number.isInteger(port) || port < 1 || port > MAX_PORT)
    throw new Error(`--debugger-port must be between 1 and ${MAX_PORT}`);
  const reservation = reservePort(port, session);
  if (!reservation.reserved)
    throw new Error(`debugger port ${port} is reserved by live-check session ${reservation.holder}`);
  if (!(await isPortFree(port))) {
    releasePort(port, session);
    throw new Error(`debugger port ${port} is already in use`);
  }
  return port;
}

async function reserveFreePort(session: string): Promise<number> {
  const [from, to] = DEBUGGER_PORT_RANGE;
  for (let port = from; port <= to; port++) {
    if (!(await isPortFree(port)) || !reservePort(port, session).reserved)
      continue;
    // Re-checked after reserving: something outside live-check may have bound it meanwhile.
    if (await isPortFree(port))
      return port;
    releasePort(port, session);
  }
  throw new Error(`no free debugger port in ${from}-${to}; pass --debugger-port`);
}

async function reserveDebuggerPort(opts: StartOptions, session: string): Promise<number> {
  return opts.debuggerPort === undefined ? reserveFreePort(session) : reserveRequestedPort(opts.debuggerPort, session);
}

/**
 * Refuses a second Electron session from one checkout.
 *
 * @remarks
 * The dev build bakes the Vite URL into the main process bundle under `app/dist`, one per
 * checkout, so two Electron sessions from the same checkout both load whichever app built last.
 * Sessions from other checkouts have their own `app/dist` and are fine.
 */
function refuseSecondElectron(checkout: string): void {
  for (const name of listSessionNames()) {
    const other = readSession(name);
    if (other?.mode === 'electron' && other.checkout === checkout && isAlive(other.pid)) {
      throw new Error(
        `electron session ${name} already runs from this checkout, and both would load the same app `
        + '(the dev main build in app/dist is shared). Stop it first, or use --mode web.',
      );
    }
  }
}

/**
 * Electron keeps saved passwords and app config in a userData dir every dev instance shares.
 * On Linux it follows `XDG_CONFIG_HOME`, so a session can get its own; other platforms cannot.
 */
function isolatedUserDataDir(session: string, wanted: boolean): string | undefined {
  if (!wanted || os.platform() !== 'linux')
    return undefined;
  const dir = path.join(os.tmpdir(), 'rotki-live-check', session);
  fs.mkdirSync(dir, { recursive: true });
  return dir;
}

function launcherEnv(session: string, debuggerPort: number | undefined, userData: string | undefined): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env, [CHILDREN_FILE_ENV]: childrenFile(session) };
  for (const key of INHERITED_INSTANCE_KEYS)
    delete env[key];
  if (debuggerPort !== undefined)
    env.DEBUGGER_PORT = String(debuggerPort);
  if (userData)
    env.XDG_CONFIG_HOME = userData;
  return env;
}

function launcherArgs(session: string, opts: StartOptions): string[] {
  return [
    ...(opts.mode === 'web' ? ['--web'] : []),
    '--instance',
    session,
    opts.seed ? '--seed' : '--no-seed',
    '--managed-env-file',
    managedEnvFile(session),
  ];
}

interface Launched {
  pid: number;
  launcherLog: string;
  userData: string | undefined;
}

/** Spawns the launcher. Removes throwaway userData if spawning fails. */
function launch(frontendDir: string, session: string, opts: StartOptions, debuggerPort: number | undefined): Launched {
  let userData: string | undefined;
  try {
    userData = opts.mode === 'electron' ? isolatedUserDataDir(session, opts.isolateUserData) : undefined;
    const logDir = path.join(frontendDir, 'logs', 'live-check');
    fs.mkdirSync(logDir, { recursive: true });
    const launcherLog = path.join(logDir, `${session}.log`);
    const pid = spawnLauncher({
      frontendDir,
      args: launcherArgs(session, opts),
      env: launcherEnv(session, debuggerPort, userData),
      logFile: launcherLog,
    });
    return { pid, launcherLog, userData };
  }
  catch (error) {
    if (userData)
      fs.rmSync(userData, { recursive: true, force: true });
    throw error;
  }
}

/**
 * Starts a fresh, isolated instance and returns once every service answers.
 *
 * @remarks
 * A failed start is torn down before the error is raised, so it leaves nothing running.
 */
export async function startSession(frontendDir: string, checkout: string, opts: StartOptions): Promise<StartResult> {
  const session = freshSessionName();
  const debuggerPort = opts.mode === 'electron' ? await reserveDebuggerPort(opts, session) : undefined;
  let launched: SessionRecord | undefined;

  /** Publish the launcher under the registry lock before another Electron start can check for it. */
  function launchAndRecord(): SessionRecord {
    if (opts.mode === 'electron')
      refuseSecondElectron(checkout);
    const { pid, launcherLog, userData } = launch(frontendDir, session, opts, debuggerPort);
    launched = {
      version: 1,
      session,
      mode: opts.mode,
      checkout,
      pid,
      startedAt: new Date().toISOString(),
      launcherLog,
      debuggerPort,
      isolatedUserData: userData,
    };
    writeSession(launched);
    return launched;
  }

  async function cleanup(recorded: boolean): Promise<void> {
    if (recorded)
      await stopSession(session, checkout);
    else if (launched)
      await stopRecordedSession(launched);
    else if (debuggerPort !== undefined)
      releasePort(debuggerPort, session);
  }

  let recorded = false;
  const deadline = Date.now() + opts.timeoutMinutes * 60_000;
  try {
    const record = opts.mode === 'electron' ? await withRegistryLock(launchAndRecord) : launchAndRecord();
    recorded = true;
    const { pid, launcherLog, isolatedUserData: userData } = record;
    const slot = await waitForSlot(record, deadline);
    writeSession({ ...record, slot });
    const urls = serviceUrls(portsForSlot(slot), debuggerPort);
    await waitForServices(record, urls, deadline);
    const dir = resolveInstanceDir(session);
    return {
      session,
      mode: opts.mode,
      pid,
      instance: { name: session, slot, dir, seeded: readMetadata(dir)?.seeded === true },
      urls,
      logs: { launcher: launcherLog, services: path.join(frontendDir, 'logs') },
      userData: userData ?? (opts.mode === 'electron' ? 'shared with every dev instance' : 'not used in web mode'),
      stop: `pnpm run live-check stop ${session}`,
    };
  }
  catch (error) {
    try {
      await cleanup(recorded);
    }
    catch (cleanupError) {
      throw new Error(`${errorMessage(error)}\ncleanup also failed: ${errorMessage(cleanupError)}`);
    }
    throw error;
  }
}
