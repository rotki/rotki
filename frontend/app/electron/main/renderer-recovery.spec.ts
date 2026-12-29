import type { LogService } from '@electron/main/log-service';
import type { RenderProcessGoneDetails, WebContents } from 'electron';
import { EventEmitter } from 'node:events';
import { IpcCommands } from '@electron/ipc-commands';
import { createMock } from '@test/utils/create-mock';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { RendererRecovery } from './renderer-recovery';

const { relaunch, showMessageBox } = vi.hoisted(() => ({
  relaunch: vi.fn<() => void>(),
  showMessageBox: vi.fn<() => Promise<{ response: number }>>(),
}));

vi.mock('electron', () => ({ app: { relaunch }, dialog: { showMessageBox } }));

describe('renderer recovery', () => {
  const events = new EventEmitter();
  const ipc = new EventEmitter();
  const logError = vi.fn<LogService['error']>();
  const logger = createMock<LogService>({ error: logError });
  const reload = vi.fn<() => void>();
  const quit = vi.fn<() => void>();
  let recovery: RendererRecovery;

  function terminate(reason: RenderProcessGoneDetails['reason'] = 'killed'): void {
    events.emit('render-process-gone', {}, { exitCode: 137, reason });
  }

  function recovering(): boolean {
    const event = { returnValue: false };
    ipc.emit(IpcCommands.SYNC_RENDERER_RECOVERY, event);
    return event.returnValue;
  }

  beforeEach(() => {
    vi.useFakeTimers({ toFake: ['performance', 'setTimeout', 'clearTimeout'] });
    vi.clearAllMocks();
    showMessageBox.mockResolvedValue({ response: 1 });
    const contents = Object.assign(createMock<WebContents>(), {
      getURL: () => 'app://localhost/index.html',
      ipc,
      isDestroyed: () => false,
      off: events.off.bind(events),
      on: events.on.bind(events),
      reload,
    });
    recovery = new RendererRecovery(contents, logger, quit);
  });

  afterEach(() => {
    recovery.stop();
    vi.useRealTimers();
  });

  it.each(['killed', 'oom', 'crashed', 'memory-eviction'] as const)('should recover after %s and allow a later incident', (reason) => {
    expect(recovering()).toBe(false);
    terminate(reason);
    expect(logError).toHaveBeenCalledWith(`Renderer terminated (reason: ${reason}, exit code: 137)`);
    expect(reload).toHaveBeenCalledOnce();
    expect(recovering()).toBe(true);
    ipc.emit(IpcCommands.RENDERER_RECOVERED);
    expect(recovering()).toBe(false);
    vi.advanceTimersByTime(60_000);
    terminate();
    expect(reload).toHaveBeenCalledTimes(2);
    expect(showMessageBox).not.toHaveBeenCalled();
  });

  it('should offer one restart for repeated crashes even after a successful reload', async () => {
    showMessageBox.mockResolvedValue({ response: 0 });
    terminate();
    ipc.emit(IpcCommands.RENDERER_RECOVERED);
    terminate();
    terminate();
    await vi.runAllTimersAsync();
    expect(reload).toHaveBeenCalledOnce();
    expect(showMessageBox).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ buttons: ['Restart rotki', 'Quit'], cancelId: 1 }));
    expect(relaunch).toHaveBeenCalledOnce();
    expect(quit).toHaveBeenCalledOnce();
  });

  it('should offer quit when only the page loads and the app never recovers', async () => {
    terminate();
    events.emit('did-finish-load');
    ipc.emit(IpcCommands.RENDERER_READY);
    await vi.advanceTimersByTimeAsync(45_000);
    expect(showMessageBox).toHaveBeenCalledOnce();
    expect(relaunch).not.toHaveBeenCalled();
    expect(quit).toHaveBeenCalledOnce();
  });

  it('should fall back immediately on a main frame load failure only', () => {
    terminate();
    events.emit('did-fail-load', {}, -2, 'Failed', '', false);
    expect(showMessageBox).not.toHaveBeenCalled();
    events.emit('did-fail-load', {}, -2, 'Failed', '', true);
    expect(showMessageBox).toHaveBeenCalledOnce();
  });

  it('should leave clean exits alone and cancel recovery on shutdown', () => {
    terminate('clean-exit');
    expect(reload).not.toHaveBeenCalled();
    terminate();
    recovery.stop();
    terminate();
    vi.runAllTimers();
    expect(reload).toHaveBeenCalledOnce();
    expect(showMessageBox).not.toHaveBeenCalled();
  });

  it('should ignore a pending dialog response after shutdown starts', async () => {
    showMessageBox.mockResolvedValue({ response: 0 });
    terminate('launch-failed');
    expect(showMessageBox).toHaveBeenCalledOnce();
    recovery.stop();
    await vi.runAllTimersAsync();
    expect(relaunch).not.toHaveBeenCalled();
    expect(quit).not.toHaveBeenCalled();
  });
});
