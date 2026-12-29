import type { PendingTask } from '@/modules/core/tasks/types';
import { promiseTimeout } from '@vueuse/core';
import { z } from 'zod';
import { useUsersApi } from '@/modules/auth/use-users-api';
import { useTaskApi } from '@/modules/core/tasks/use-task-api';
import { isRendererRecovering } from '@/modules/shell/app/renderer-recovery';
import { useInterop } from '@/modules/shell/app/use-electron-interop';

const TRANSITION = 'rotki.session-transition';
const EXPIRY = 'rotki.idle-expiry';

const Transition = z.discriminatedUnion('kind', [
  z.object({ kind: z.literal('unlock'), taskId: z.number().optional(), username: z.string() }),
  z.object({ kind: z.enum(['logout', 'lock']), username: z.string() }),
]);

/** Same window only. Never persist credentials or replay the interrupted request. */
function record(transition: z.infer<typeof Transition>): void {
  if (window.interop)
    sessionStorage.setItem(TRANSITION, JSON.stringify(transition));
}

export function finishTransition(): void {
  if (window.interop)
    sessionStorage.removeItem(TRANSITION);
}

export function markLogout(username: string, forgetPassword: boolean): void {
  record({ kind: forgetPassword ? 'lock' : 'logout', username });
  setIdleExpiry(0);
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
async function settleUnlock(taskId?: number): Promise<void> {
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

/** Returns true when the replacement must show the login form instead of resuming. */
export async function reconcileSession(lastLogin: string): Promise<boolean> {
  const expiry = idleExpiry();
  const expired = expiry > 0 && Date.now() >= expiry;
  const raw = sessionStorage.getItem(TRANSITION);
  if (!raw && !expired)
    return false;

  // The idle timer can start before the new profile replaces lastLogin.
  const transition: z.infer<typeof Transition> = raw
    ? Transition.parse(JSON.parse(raw))
    : { kind: 'lock', username: lastLogin };
  const { checkIfLogged, logout } = useUsersApi();
  const { clearPassword, notifyUserLogout, resetMcpSession, resetTray } = useInterop();
  if (transition.kind === 'unlock')
    await settleUnlock(transition.taskId);
  if (expired || transition.kind === 'lock')
    await clearPassword();

  notifyUserLogout();
  resetTray();
  if (await checkIfLogged(transition.username))
    await logout(transition.username);
  await resetMcpSession();
  setIdleExpiry(0);
  finishTransition();
  return true;
}
