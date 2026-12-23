import fs from 'node:fs';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { isSessionName, ownershipProblem } from '../../app/shared/live-check';
import { isSameProcess, readChildren } from '../../app/shared/process-identity';
import { cleanInstance } from '../dev-instance/lifecycle';
import { resolveInstanceDir } from '../dev-instance/paths';
import { pidForPort } from '../dev-instance/port-probe';
import { portsForSlot } from '../dev-instance/port-registry';
import { readMetadata } from '../dev-instance/sidecar';
import { releasePort } from './port-lock';
import { isAlive, isPortFree, processArgs, signalTree } from './processes';
import { childrenFile, managedEnvFile, readSession, removeSessionFiles, type SessionRecord } from './store';

/** How long the launcher gets to shut its tree down after SIGINT. */
const GRACEFUL_MS = 60_000;

/** How long the session's leftover processes get after their own SIGINT. */
const LISTENER_MS = 20_000;

const KILL_MS = 10_000;

const POLL_MS = 500;

export interface StopOptions {
  dryRun?: boolean;
  keepInstance?: boolean;
}

export interface StopResult {
  session: string;
  dryRun: boolean;
  /** What was (or, in a dry run, would be) signalled and removed. */
  launcherPid: number;
  ports: number[];
  removed: string[];
  forced: boolean;
}

/** The instance slot's ports, plus Electron's CDP port, which sits outside the slot. */
function sessionPorts(record: SessionRecord, slot: number | undefined): number[] {
  return [
    ...(slot === undefined ? [] : Object.values(portsForSlot(slot))),
    ...(record.debuggerPort === undefined ? [] : [record.debuggerPort]),
  ];
}

async function heldPorts(ports: number[]): Promise<number[]> {
  const held: number[] = [];
  for (const port of ports) {
    if (!(await isPortFree(port)))
      held.push(port);
  }
  return held;
}

async function waitUntil(condition: () => Promise<boolean>, timeoutMs: number): Promise<boolean> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (await condition())
      return true;
    await sleep(POLL_MS);
  }
  return condition();
}

/**
 * The pids holding `ports` whose command line names the session's instance dir
 * (core, colibri and starling get it as their data directory). Anything else is left alone.
 */
function ownListeners(ports: number[], instanceDir: string): number[] {
  const pids = new Set<number>();
  for (const port of ports) {
    const pid = pidForPort(port);
    const args = pid === undefined ? undefined : processArgs(pid);
    if (pid !== undefined && args?.includes(instanceDir))
      pids.add(pid);
  }
  return [...pids];
}

/**
 * The children the session's process pool recorded that are still those same processes.
 *
 * @remarks
 * The pool starts each child in a process group of its own, so a signal to the launcher's group
 * never reaches them; the launcher forwards it. When the launcher died, these records are how
 * Vite and Electron, whose command lines name neither the instance nor the session, are found.
 */
function recordedChildren(session: string): number[] {
  return readChildren(childrenFile(session))
    .filter(child => isAlive(child.pid) && isSameProcess(child))
    .map(child => child.pid);
}

async function stopProcesses(record: SessionRecord, ports: number[], instanceDir: string): Promise<boolean> {
  const stopped = async (): Promise<boolean> => !isAlive(record.pid)
    && recordedChildren(record.session).length === 0
    && (await heldPorts(ports)).length === 0;
  if (isAlive(record.pid)) {
    signalTree(record.pid, 'SIGINT');
    if (await waitUntil(stopped, GRACEFUL_MS))
      return false;
  }
  else if (await stopped()) {
    return false;
  }

  /** Recheck child identities and listener ownership after each grace period, since pids can be reused. */
  async function signalLeftovers(signal: 'SIGINT' | 'SIGKILL'): Promise<void> {
    const held = await heldPorts(ports);
    const pids = new Set([...recordedChildren(record.session), ...ownListeners(held, instanceDir)]);
    for (const pid of pids)
      signalTree(pid, signal);
  }

  await signalLeftovers('SIGINT');
  if (await waitUntil(stopped, LISTENER_MS))
    return false;

  const { session, checkout } = record;
  const launcherArgs = processArgs(record.pid);
  if (launcherArgs !== undefined && !ownershipProblem({ session, checkout, launcherArgs }, checkout))
    signalTree(record.pid, 'SIGKILL');
  await signalLeftovers('SIGKILL');
  if (await waitUntil(stopped, KILL_MS))
    return true;
  const held = await heldPorts(ports);
  throw new Error(
    `session ${record.session} still has processes or listeners after SIGKILL (held ports: ${held.join(', ') || 'none'}); left the session files in place. `
    + 'Find their owners (see the platform table in the live-check skill) before removing anything.',
  );
}

/** The session's record, once it is clear this checkout may stop it. */
function ownedSession(session: string, checkout: string): SessionRecord {
  if (!isSessionName(session))
    throw new Error(`"${session}" is not a live-check session name; only sessions this CLI started can be stopped with it`);
  const record = readSession(session);
  if (!record)
    throw new Error(`no live-check session "${session}"; run \`pnpm run live-check list\``);
  const problem = ownershipProblem({ session, checkout: record.checkout, launcherArgs: processArgs(record.pid) }, checkout);
  if (problem)
    throw new Error(`refusing to stop "${session}": ${problem}`);
  return record;
}

/** Removes the shared parent of the throwaway userData dirs once the last session is gone. */
function removeIfEmpty(dir: string): void {
  try {
    fs.rmdirSync(dir);
  }
  catch {
    // Another session still has its dir there, or it is already gone.
  }
}

function plannedRemovals(record: SessionRecord, instanceDir: string, keepInstance: boolean): string[] {
  return [
    ...(keepInstance ? [] : [instanceDir]),
    ...(record.isolatedUserData ? [record.isolatedUserData] : []),
  ];
}

async function removeCreated(record: SessionRecord, instanceDir: string, keepInstance: boolean): Promise<string[]> {
  const removed: string[] = [];
  if (!keepInstance) {
    // Called even when the dir is gone, so the port slot is still released.
    const existed = fs.existsSync(instanceDir);
    await cleanInstance(record.session, { yes: true, envFile: managedEnvFile(record.session) });
    if (fs.existsSync(instanceDir))
      throw new Error(`could not remove ${instanceDir}; the session files were kept`);
    if (existed)
      removed.push(instanceDir);
  }
  if (record.isolatedUserData && fs.existsSync(record.isolatedUserData)) {
    fs.rmSync(record.isolatedUserData, { recursive: true, force: true });
    removed.push(record.isolatedUserData);
    removeIfEmpty(path.dirname(record.isolatedUserData));
  }
  const lock = record.debuggerPort === undefined ? undefined : releasePort(record.debuggerPort, record.session);
  return [...removed, ...(lock ? [lock] : []), ...removeSessionFiles(record.session)];
}

/**
 * Stops a session this checkout started, then removes what that session created: the instance,
 * its port slot, the session's env block and its record. The launcher log is kept as evidence.
 */
export async function stopSession(session: string, checkout: string, opts: StopOptions = {}): Promise<StopResult> {
  return stopRecordedSession(ownedSession(session, checkout), opts);
}

/** Also used when the launcher started but its first record could not be persisted. */
export async function stopRecordedSession(record: SessionRecord, opts: StopOptions = {}): Promise<StopResult> {
  const { session } = record;
  const instanceDir = resolveInstanceDir(session);
  const keepInstance = opts.keepInstance === true;
  const slot = record.slot ?? readMetadata(instanceDir)?.portSlot;
  const owned = sessionPorts(record, slot);
  const result = { session, launcherPid: record.pid, ports: await heldPorts(owned) };
  if (opts.dryRun)
    return { ...result, dryRun: true, removed: plannedRemovals(record, instanceDir, keepInstance), forced: false };

  const forced = await stopProcesses(record, owned, instanceDir);
  return { ...result, dryRun: false, removed: await removeCreated(record, instanceDir, keepInstance), forced };
}
