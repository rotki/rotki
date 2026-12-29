import type { LogService } from '@electron/main/log-service';
import { IpcCommands } from '@electron/ipc-commands';
import { startPromise } from '@shared/utils';
import { app, dialog, type WebContents } from 'electron';

const CRASH_WINDOW_MS = 60_000;
const RECOVERY_TIMEOUT_MS = 45_000;

/**
 * Owns one main window's recovery. The renderer cannot keep the retry budget itself:
 * every crash loses its entire JavaScript state, including any previous attempt.
 */
export class RendererRecovery {
  private lastAttempt = -Infinity;
  private timeout?: ReturnType<typeof setTimeout>;
  private prompting = false;
  private stopped = false;

  /** A crash during the first navigation can also reject the initial loadURL promise. */
  get active(): boolean {
    return this.prompting || this.timeout !== undefined;
  }

  constructor(
    private readonly contents: WebContents,
    private readonly logger: LogService,
    private readonly quit: () => void,
  ) {
    contents.on('render-process-gone', this.onGone);
    contents.on('did-fail-load', this.onLoadFailure);
    contents.ipc.on(IpcCommands.SYNC_RENDERER_RECOVERY, this.onQuery);
    contents.ipc.on(IpcCommands.RENDERER_RECOVERED, this.onRecovered);
  }

  private readonly onQuery = (event: Electron.IpcMainEvent): void => {
    event.returnValue = this.timeout !== undefined;
  };

  private readonly onRecovered = (): void => {
    if (this.timeout === undefined)
      return;

    this.cancelTimeout();
    this.logger.info('Renderer recovered');
  };

  private readonly onGone = (_event: Electron.Event, { reason, exitCode }: Electron.RenderProcessGoneDetails): void => {
    if (reason === 'clean-exit' || this.prompting || this.stopped || this.contents.isDestroyed())
      return;

    this.logger.error(`Renderer terminated (reason: ${reason}, exit code: ${exitCode})`);
    const now = performance.now();
    if (this.timeout !== undefined || now - this.lastAttempt < CRASH_WINDOW_MS
      || reason === 'launch-failed' || reason === 'integrity-failure' || !this.contents.getURL()) {
      this.fail();
      return;
    }

    this.lastAttempt = now;
    this.reload();
  };

  private reload(): void {
    this.timeout = setTimeout(() => {
      this.logger.error('Renderer recovery timed out');
      this.fail();
    }, RECOVERY_TIMEOUT_MS);
    try {
      this.contents.reload();
    }
    catch (error: unknown) {
      this.logger.error('Could not reload renderer', error);
      this.fail();
    }
  }

  private readonly onLoadFailure = (_event: Electron.Event, code: number, description: string, _url: string, mainFrame: boolean): void => {
    if (mainFrame && this.timeout !== undefined) {
      this.logger.error(`Renderer recovery failed to load (${code}): ${description}`);
      this.fail();
    }
  };

  private cancelTimeout(): void {
    clearTimeout(this.timeout);
    this.timeout = undefined;
  }

  private fail(): void {
    this.cancelTimeout();
    if (this.prompting || this.stopped)
      return;

    this.prompting = true;
    startPromise(this.prompt());
  }

  private async prompt(): Promise<void> {
    const { response } = await dialog.showMessageBox({
      type: 'error',
      title: 'rotki',
      message: 'The rotki window stopped working and could not be restored.',
      detail: 'Restart rotki to continue, or quit and reopen it later. Unsaved changes may have been lost.',
      buttons: ['Restart rotki', 'Quit'],
      cancelId: 1,
    });
    if (this.stopped)
      return;

    if (response === 0)
      app.relaunch();
    this.quit();
  }

  stop(): void {
    if (this.stopped)
      return;

    this.stopped = true;
    this.cancelTimeout();
    if (this.contents.isDestroyed())
      return;

    this.contents.off('render-process-gone', this.onGone);
    this.contents.off('did-fail-load', this.onLoadFailure);
    this.contents.ipc.off(IpcCommands.SYNC_RENDERER_RECOVERY, this.onQuery);
    this.contents.ipc.off(IpcCommands.RENDERER_RECOVERED, this.onRecovered);
  }
}
