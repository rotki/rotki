import type { TaskStatus } from '@/modules/core/tasks/types';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { finishTransition, markLogout, reconcileSession, recordRestoreTask, setIdleExpiry, trackUnlock } from './renderer-session';

const { checkIfLogged, discardTaskResult, logout, queryTasks } = vi.hoisted(() => ({
  checkIfLogged: vi.fn<(name: string) => Promise<boolean>>(),
  discardTaskResult: vi.fn<(id: number) => Promise<void>>(),
  logout: vi.fn<(name: string) => Promise<boolean>>(),
  queryTasks: vi.fn<(sessionless?: boolean) => Promise<TaskStatus>>(),
}));

vi.mock('@/modules/auth/use-users-api', () => ({
  useUsersApi: (): object => ({ checkIfLogged, logout }),
}));

vi.mock('@/modules/core/tasks/use-task-api', () => ({
  useTaskApi: (): object => ({ discardTaskResult, queryTasks }),
}));

describe('desktop session recovery', () => {
  const clearPassword = vi.fn<() => Promise<void>>();

  beforeEach(() => {
    vi.useFakeTimers();
    vi.stubGlobal('interop', {
      clearPassword,
      notifyUserLogout: vi.fn(),
      resetMcpSession: vi.fn(),
      updateTray: vi.fn(),
    });
    checkIfLogged.mockResolvedValue(true);
    logout.mockResolvedValue(true);
  });

  afterEach(() => {
    sessionStorage.clear();
    vi.unstubAllGlobals();
    vi.useRealTimers();
    vi.resetAllMocks();
  });

  it.each(['', 'alice'])('should wait for a partial unlock with previous login "%s" before locking core', async (lastLogin) => {
    await trackUnlock('alice', async () => ({ taskId: 0 }));
    queryTasks.mockResolvedValueOnce({ pending: [0], completed: [] })
      .mockResolvedValueOnce({ pending: [5], completed: [0, 3] });

    const recovered = reconcileSession(lastLogin);
    await vi.advanceTimersByTimeAsync(100);
    expect(logout).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(500);
    expect(await recovered).toBe(true);
    expect(queryTasks).toHaveBeenCalledWith(true);
    expect(discardTaskResult).toHaveBeenCalledExactlyOnceWith(0);
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
    expect(clearPassword).not.toHaveBeenCalled();
  });

  it('should lock the profile being opened when its idle deadline passes before the handoff', async () => {
    await trackUnlock('alice', async () => ({ taskId: 7 }));
    queryTasks.mockResolvedValue({ pending: [], completed: [] });
    setIdleExpiry(Date.now());

    expect(await reconcileSession('bob')).toBe(true);
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(await reconcileSession('bob')).toBe(false);
  });

  it.each([
    { reason: 'lock', interrupt: (): void => markLogout('alice', true) },
    { reason: 'expiry', interrupt: (): void => setIdleExpiry(Date.now()) },
  ])('should forget the password before waiting for a restore on $reason', async ({ interrupt }) => {
    recordRestoreTask(12);
    interrupt();
    queryTasks.mockResolvedValueOnce({ pending: [12], completed: [] })
      .mockResolvedValueOnce({ pending: [], completed: [12] });

    const recovered = reconcileSession('alice');
    await vi.advanceTimersByTimeAsync(100);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(logout).not.toHaveBeenCalled();

    await vi.advanceTimersByTimeAsync(500);
    expect(await recovered).toBe(true);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
  });

  it('should also forget the password if the idle deadline passes while settling a restore', async () => {
    recordRestoreTask(12);
    setIdleExpiry(Date.now() + 200);
    queryTasks.mockResolvedValueOnce({ pending: [12], completed: [] })
      .mockResolvedValueOnce({ pending: [], completed: [12] });

    const recovered = reconcileSession('alice');
    await vi.advanceTimersByTimeAsync(100);
    expect(clearPassword).not.toHaveBeenCalled();
    await vi.advanceTimersByTimeAsync(500);
    expect(await recovered).toBe(true);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
  });

  it('should close Core on failed resume even if the idle deadline is still ahead', async () => {
    setIdleExpiry(Date.now() + 1000);

    expect(await reconcileSession('alice', true)).toBe(true);
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
    expect(clearPassword).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1000);
    expect(await reconcileSession('alice')).toBe(false);
  });

  it('should leave a completed unlock alone', async () => {
    await trackUnlock('alice', async () => ({ taskId: 4 }));
    finishTransition();
    expect(await reconcileSession('alice')).toBe(false);
    expect(queryTasks).not.toHaveBeenCalled();
    expect(logout).not.toHaveBeenCalled();
  });

  it('should finish a logout even if the previous renderer never cleared its password', async () => {
    markLogout('alice', true);
    expect(await reconcileSession('alice')).toBe(true);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
    expect(await reconcileSession('alice')).toBe(false);
  });

  it('should stay locked if the backend cannot complete logout', async () => {
    markLogout('alice', false);
    logout.mockRejectedValueOnce(new Error('offline'));
    await expect(reconcileSession('alice')).rejects.toThrow('offline');
    expect(await reconcileSession('alice')).toBe(true);
    expect(logout).toHaveBeenCalledTimes(2);
  });

  it('should close a session that expired while the renderer was down', async () => {
    setIdleExpiry(Date.now() + 100);
    expect(await reconcileSession('alice')).toBe(false);
    vi.advanceTimersByTime(100);
    expect(await reconcileSession('alice')).toBe(true);
    expect(clearPassword).toHaveBeenCalledOnce();
    expect(logout).toHaveBeenCalledExactlyOnceWith('alice');
  });
});
