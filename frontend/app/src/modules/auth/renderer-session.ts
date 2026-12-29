import type { PendingTask } from '@/modules/core/tasks/types';
import { startPromise } from '@shared/utils';
import { promiseTimeout, useTimeoutFn } from '@vueuse/core';
import { z } from 'zod';
import { useUsersApi } from '@/modules/auth/use-users-api';
import { useTaskApi } from '@/modules/core/tasks/use-task-api';
import { isRendererRecovering } from '@/modules/shell/app/renderer-recovery';
import { useInterop } from '@/modules/shell/app/use-electron-interop';

const TRANSITION = 'rotki.session-transition';
const RESTORE = 'rotki.restore-task';
const EXPIRY = 'rotki.idle-expiry';

const Transition = z.discriminatedUnion('kind', [
  z.object({ kind: z.literal('unlock'), taskId: z.number().optional(), username: z.string() }),
  z.object({ kind: z.enum(['logout', 'lock', 'password']), username: z.string() }),
]);

/** Same window only. Never persist credentials or replay the interrupted request. */
function record(transition: z.infer<typeof Transition>): void {
  if (window.interop)
    sessionStorage.setItem(TRANSITION, JSON.stringify(transition));
}

export function finishTransition(): void {
  if (window.interop) {
    sessionStorage.removeItem(TRANSITION);
    sessionStorage.removeItem(RESTORE);
  }
}

/**
 * Only a fresh login can reopen Colibri after a restore. Keep the restore separate
 * from logout intent since an idle lock can arrive while the download is running.
 * An empty value means the backend has yet to acknowledge the task.
 */
export async function lockColibriForRestore(): Promise<void> {
  if (window.interop)
    sessionStorage.setItem(RESTORE, '');

  try {
    await useUsersApi().colibriLogout();
  }
  catch (error: unknown) {
    if (window.interop)
      sessionStorage.removeItem(RESTORE);
    throw error;
  }
}

export function recordRestoreTask(taskId: number): void {
  if (window.interop)
    sessionStorage.setItem(RESTORE, String(taskId));
}

export function markLogout(username: string, forgetPassword: boolean): void {
  record({ kind: forgetPassword ? 'lock' : 'logout', username });
  setIdleExpiry(0);
}

/** A rekey can leave Core open and Colibri locked. A concurrent logout owns its own marker. */
export function markPasswordChange(username: string): () => void {
  const marker = JSON.stringify({ kind: 'password', username } satisfies z.infer<typeof Transition>);
  if (window.interop && !sessionStorage.getItem(TRANSITION))
    sessionStorage.setItem(TRANSITION, marker);

  return () => {
    if (window.interop && sessionStorage.getItem(TRANSITION) === marker)
      sessionStorage.removeItem(TRANSITION);
  };
}

/** Core can already report loggedin before the task completes and before Colibri opens. */
export async function trackUnlock(username: string, submit: () => Promise<PendingTask>): Promise<PendingTask> {
  setIdleExpiry(0);
  record({ kind: 'unlock', username });
  const task = await submit();
  record({ kind: 'unlock', taskId: task.taskId, username });
  return task;
}

export function isRecoveringSession(): boolean {
  return isRendererRecovering() && !sessionStorage.getItem(TRANSITION);
}

export function idleExpiry(): number {
  return window.interop ? Number(sessionStorage.getItem(EXPIRY)) : 0;
}

export function setIdleExpiry(expiry: number): void {
  if (!window.interop)
    return;

  if (expiry)
    sessionStorage.setItem(EXPIRY, String(expiry));
  else
    sessionStorage.removeItem(EXPIRY);
}

/** Before the task acknowledgement, only the window's client ID identifies its outstanding work. */
async function settleSessionTask(taskId?: number): Promise<void> {
  const { discardTaskResult, queryTasks } = useTaskApi();
  const matches = (id: number): boolean => taskId === undefined || taskId === id;
  let tasks = await queryTasks(true);
  while (tasks.pending.some(matches)) {
    await promiseTimeout(500);
    tasks = await queryTasks(true);
  }
  for (const id of tasks.completed.filter(matches))
    await discardTaskResult(id);
}

async function settleInterruptedWork(transition: z.infer<typeof Transition>, restore: string | null): Promise<void> {
  const { clearPassword } = useInterop();
  const forgetPassword = idleExpired() || transition.kind === 'lock' || transition.kind === 'password';
  if (forgetPassword)
    await clearPassword();

  if (transition.kind === 'unlock')
    await settleSessionTask(transition.taskId);
  if (restore !== null)
    await settleSessionTask(restore === '' ? undefined : Number(restore));

  if (!forgetPassword && idleExpired())
    await clearPassword();
}

export function idleExpired(): boolean {
  const expiry = idleExpiry();
  return expiry > 0 && Date.now() >= expiry;
}

/** A stalled connection or restore must not keep auto-login enabled past the idle deadline. */
export function useRecoveryDeadline(): void {
  if (!isRendererRecovering())
    return;

  const deadline = idleExpiry();
  if (!deadline)
    return;

  useTimeoutFn(() => {
    if (isRendererRecovering() && idleExpired())
      startPromise(useInterop().clearPassword());
  }, Math.max(0, deadline - Date.now()));
}

/** Returns true when the replacement must show the login form instead of resuming. */
export async function reconcileSession(lastLogin: string, failedResume = false): Promise<boolean> {
  const raw = sessionStorage.getItem(TRANSITION);
  const restore = sessionStorage.getItem(RESTORE);
  if (!raw && restore === null && !idleExpired() && !failedResume)
    return false;

  // The idle timer can start before the new profile replaces lastLogin.
  const transition: z.infer<typeof Transition> = raw
    ? Transition.parse(JSON.parse(raw))
    : { kind: 'logout', username: lastLogin };
  const { checkIfLogged, logout } = useUsersApi();
  const { notifyUserLogout, resetMcpSession, resetTray } = useInterop();
  await settleInterruptedWork(transition, restore);

  notifyUserLogout();
  resetTray();
  if (await checkIfLogged(transition.username))
    await logout(transition.username);
  await resetMcpSession();
  setIdleExpiry(0);
  finishTransition();
  return true;
}
