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
import { errorMessage } from '../dev-instance/format';
import { resolveInstanceDir } from '../dev-instance/paths';
import { MAX_PORT, portsForSlot } from '../dev-instance/port-registry';
import { readMetadata } from '../dev-instance/sidecar';
import { findFreePort, isAlive, isPortFree, spawnLauncher } from './processes';
import { stopRecordedSession, stopSession } from './stop';
import { managedEnvFile, sessionFile, type SessionRecord, writeSession } from './store';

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
  if (urls.cdp)
    checks.push(`${urls.cdp}/json/version`);
  let pending = checks;
  while (Date.now() < deadline) {
    const results = await Promise.all(pending.map(answers));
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

async function pickDebuggerPort(requested: number | undefined): Promise<number> {
  if (requested !== undefined) {
    if (!Number.isInteger(requested) || requested < 1 || requested > MAX_PORT)
      throw new Error(`--debugger-port must be between 1 and ${MAX_PORT}`);
    if (!(await isPortFree(requested)))
      throw new Error(`debugger port ${requested} is already in use`);
    return requested;
  }
  const port = await findFreePort(...DEBUGGER_PORT_RANGE);
  if (port === undefined)
    throw new Error(`no free debugger port in ${DEBUGGER_PORT_RANGE.join('-')}; pass --debugger-port`);
  return port;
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

function launcherEnv(debuggerPort: number | undefined, userData: string | undefined): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = { ...process.env };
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

/**
 * Starts a fresh, isolated instance and returns once every service answers.
 *
 * @remarks
 * A failed start is torn down before the error is raised, so it leaves nothing running.
 */
export async function startSession(frontendDir: string, checkout: string, opts: StartOptions): Promise<StartResult> {
  const session = freshSessionName();
  const debuggerPort = opts.mode === 'electron' ? await pickDebuggerPort(opts.debuggerPort) : undefined;
  const userData = opts.mode === 'electron' ? isolatedUserDataDir(session, opts.isolateUserData) : undefined;
  const logDir = path.join(frontendDir, 'logs', 'live-check');
  fs.mkdirSync(logDir, { recursive: true });
  const launcherLog = path.join(logDir, `${session}.log`);

  const pid = spawnLauncher({
    frontendDir,
    args: launcherArgs(session, opts),
    env: launcherEnv(debuggerPort, userData),
    logFile: launcherLog,
  });
  const record: SessionRecord = {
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

  let recorded = false;
  const deadline = Date.now() + opts.timeoutMinutes * 60_000;
  try {
    writeSession(record);
    recorded = true;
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
      if (recorded)
        await stopSession(session, checkout);
      else
        await stopRecordedSession(record);
    }
    catch (cleanupError) {
      throw new Error(`${errorMessage(error)}\ncleanup also failed: ${errorMessage(cleanupError)}`);
    }
    throw error;
  }
}
