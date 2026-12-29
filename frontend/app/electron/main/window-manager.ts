import type { LogService } from '@electron/main/log-service';
import type { BackendCode, OAuthResult } from '@shared/ipc';
import type { UnusableBinary } from '@shared/starling/binary-types';
import fs from 'node:fs';
import path from 'node:path';
import process from 'node:process';
import { IpcCommands } from '@electron/ipc-commands';
import { ContextMenuHandler } from '@electron/main/context-menu-handler';
import { createProtocol } from '@electron/main/create-protocol';
import { getDevServerUrl } from '@electron/main/dev-server-url';
import { NavigationHandler } from '@electron/main/navigation-handler';
import { parseToken } from '@electron/main/oauth-utils';
import { RendererRecovery } from '@electron/main/renderer-recovery';
import { StartupErrorChannel } from '@electron/main/startup-error';
import { WindowConfig } from '@electron/main/window-config';
import { assert } from '@rotki/common';
import { startPromise, wait } from '@shared/utils';
import { BrowserWindow } from 'electron';
import windowStateKeeper from 'electron-window-state';

interface WindowManagerListener {
  onWindowVisibilityChanged: (isVisible: boolean) => void;
}

export class WindowManager {
  private window: BrowserWindow | null = null;
  private readonly navigation: NavigationHandler;
  private readonly contextMenuHandler: ContextMenuHandler;
  private readonly windowConfig: WindowConfig;
  private readonly startupError: StartupErrorChannel;

  private readonly isMac = process.platform === 'darwin';
  private recovery?: RendererRecovery;
  private forceQuit: boolean = false;

  private listener: WindowManagerListener | null = null;

  private get requireWindow(): BrowserWindow {
    const window = this.window;
    assert(window);
    return window;
  }

  private get requireListener(): WindowManagerListener {
    const listener = this.listener;
    assert(listener);
    return listener;
  }

  constructor(private readonly logger: LogService, private readonly quit: () => void) {
    this.navigation = new NavigationHandler();
    this.contextMenuHandler = new ContextMenuHandler();
    this.windowConfig = new WindowConfig();
    this.startupError = new StartupErrorChannel(logger, () => this.window);
  }

  async create(): Promise<BrowserWindow> {
    const windowState = this.createWindowState();
    this.window = new BrowserWindow(this.windowConfig.getWindowOptions(windowState));

    windowState.manage(this.window);

    this.recovery = new RendererRecovery(this.window.webContents, this.logger, this.quit);
    this.setupEventListeners(this.window);
    this.navigation.setupNavigationEvents(this.window.webContents);
    this.contextMenuHandler.setupContextMenu(this.window);
    this.startupError.listen();

    try {
      await this.loadContent(this.window);
    }
    catch (error: unknown) {
      if (!this.recovery.active)
        throw error;
    }

    return this.window;
  }

  setListener(listener: WindowManagerListener) {
    this.listener = listener;
    this.requireWindow.on('show', () => this.requireListener.onWindowVisibilityChanged(true));
    this.requireWindow.on('hide', () => this.requireListener.onWindowVisibilityChanged(true));
  };

  readonly focus = (): void => {
    const window = this.window;
    if (!window)
      return;

    if (window.isMinimized())
      window.restore();

    window.focus();
  };

  readonly forceClose = (): void => {
    this.recovery?.stop();
    this.forceQuit = true;
  };

  /**
   * Shows the window, rebuilding it when none exists. Reachable only on macOS, where closing the
   * window leaves the app running and a dock click then arrives with nothing to show.
   */
  readonly activate = async (): Promise<void> => {
    if (this.window === null)
      await this.create();
    else
      this.window.show();
  };

  readonly updateProgress = (progress: number): void => {
    this.window?.setProgressBar(progress);
  };

  private async loadContent(window: BrowserWindow): Promise<void> {
    const devServerUrl = getDevServerUrl();
    if (devServerUrl) {
      // Load extensions before the page to avoid interfering with dynamic imports
      await this.loadDevExtensions(window);
      // Load the url of the dev server if in development mode with retry logic
      await this.loadUrlWithRetry(window, devServerUrl);
      if (process.env.ENABLE_DEV_TOOLS)
        window.webContents.openDevTools();
      return;
    }

    createProtocol('app');
    // Load the index.html when not in development
    await window.loadURL('app://localhost/index.html');
  }

  /**
   * Loads the task-tracker devtools extension, when it is checked out.
   *
   * @remarks
   * In development `import.meta.dirname` is the `dist/` the main process was built into, three
   * levels below the root the extension sits in. A missing directory is not an error: the
   * extension is a convenience, not a dependency.
   */
  private async loadDevExtensions(window: BrowserWindow): Promise<void> {
    const extensionPath = path.resolve(import.meta.dirname, '..', '..', '..', 'tools', 'chrome-task-tracker');

    if (!fs.existsSync(extensionPath)) {
      this.logger.debug(`Task tracker extension not found at: ${extensionPath}`);
      return;
    }

    try {
      const extension = await window.webContents.session.extensions.loadExtension(extensionPath, {
        allowFileAccess: true,
      });
      this.logger.info(`Loaded dev extension: ${extension.name} from ${extensionPath}`);
    }
    catch (error) {
      this.logger.warn('Failed to load task tracker extension:', error);
    }
  }

  private async loadUrlWithRetry(window: BrowserWindow, url: string, maxRetries: number = 5): Promise<void> {
    let lastError: Error | null = null;

    for (let attempt = 1; attempt <= maxRetries; attempt++) {
      try {
        this.logger.debug(`Loading URL attempt ${attempt}/${maxRetries}: ${url}`);
        await window.loadURL(url);
        this.logger.debug(`Successfully loaded URL on attempt ${attempt}`);
        return;
      }
      catch (error) {
        lastError = error instanceof Error ? error : new Error(String(error));
        this.logger.warn(`Failed to load URL on attempt ${attempt}/${maxRetries}:`, error);

        // Don't retry on the last attempt
        if (attempt === maxRetries) {
          break;
        }

        // Wait with exponential backoff: 1s, 2s, 4s, 8s
        const delay = Math.min(1000 * (2 ** (attempt - 1)), 8000);
        this.logger.debug(`Retrying in ${delay}ms...`);
        await wait(delay);
      }
    }

    this.logger.error(`Failed to load URL after ${maxRetries} attempts. Last error:`, lastError);
    throw new Error(`Failed to load dev server URL after ${maxRetries} attempts: ${lastError?.message ?? 'Unknown error'}`);
  }

  private createWindowState() {
    const screen = this.windowConfig.getScreenDimensions();
    return windowStateKeeper({
      defaultWidth: screen.defaultWidth,
      defaultHeight: screen.defaultHeight,
    });
  }

  private handleClose(event: Electron.Event): void {
    event.preventDefault();

    if (this.isMac && !this.forceQuit) {
      this.window?.hide();
      return;
    }

    this.quit();
  }

  private handleClosed() {
    if (this.isMac && !this.forceQuit) {
      this.window?.hide();
    }
    else {
      this.window = null;
    }
  }

  toggleVisibility() {
    const window = this.window;
    assert(window);
    if (window.isVisible()) {
      window.hide();
    }
    else {
      window.show();
      window.focus();
    }
    return window.isVisible();
  }

  cleanup() {
    this.recovery?.stop();
    this.startupError.reset();
    this.window?.removeAllListeners('show');
    this.window?.removeAllListeners('hide');
    this.window?.removeAllListeners('close');
    this.window?.removeAllListeners('closed');
    this.listener = null;
    this.window = null;
  }

  /**
   * Like {@link cleanup}, but also destroys the BrowserWindow. Called at the end
   * of quit so the window can stay visible (shutdown screen) through teardown,
   * yet not keep the process alive afterwards (esp. Windows, no final app.exit).
   */
  destroy(): void {
    const window = this.window;
    this.cleanup();
    if (window && !window.isDestroyed())
      window.destroy();
  }

  private setupEventListeners(window: BrowserWindow) {
    window.on('close', e => this.handleClose(e));
    window.on('closed', () => this.handleClosed());
  }

  setStartupError(backendOutput: string | Error, code: BackendCode, unusableBinary?: UnusableBinary): void {
    this.startupError.set(backendOutput, code, unusableBinary);
  }

  clearStartupError(): void {
    this.startupError.clear();
  }

  sendOAuthCallback(oAuthResult: OAuthResult): void {
    try {
      if (this.window?.webContents) {
        this.window.webContents.send('oauth-callback', oAuthResult);
      }
    }
    catch (error) {
      this.logger.error('Failed to send OAuth callback:', error);
    }
  }

  /**
   * Tells the renderer we are quitting so it can swap in the shutdown screen and
   * stop talking to the backend. One-way: nothing in teardown waits on it.
   */
  notifyClosing(): void {
    this.recovery?.stop();
    this.sendIpcMessage(IpcCommands.APP_CLOSING);
  }

  sendIpcMessage(channel: string, ...args: any[]): void {
    try {
      if (this.window?.webContents) {
        this.window.webContents.send(channel, ...args);
      }
    }
    catch (error) {
      this.logger.error(`Failed to send IPC message to channel ${channel}:`, error);
    }
  }

  async openOAuthWindow(url: string): Promise<void> {
    try {
      const oauthWindow = new BrowserWindow({
        width: 800,
        height: 800,
        show: false,
        autoHideMenuBar: true,
        webPreferences: {
          nodeIntegration: false,
          contextIsolation: true,
          sandbox: true,
        },
      });

      const injectUrlDisplay = async () => {
        try {
          await oauthWindow.webContents.executeJavaScript(`
            const urlDisplay = document.createElement('input');
            urlDisplay.value = window.location.href;
            urlDisplay.readOnly = true;
            urlDisplay.style.cssText = 'position:fixed;top:0;left:0;width:100%;height:30px;z-index:10000;border:none;background:#f5f5f5;padding:5px;font-family:monospace;font-size:12px;box-sizing:border-box;';
            document.body.style.paddingTop = '30px';
            document.body.insertBefore(urlDisplay, document.body.firstChild);
          `);
        }
        catch (error) {
          this.logger.debug('Failed to inject URL display:', error);
        }
      };

      await oauthWindow.loadURL(url);
      await injectUrlDisplay();

      // Re-inject URL display after each navigation
      oauthWindow.webContents.on('did-finish-load', () => {
        startPromise(injectUrlDisplay());
      });

      oauthWindow.show();

      // Listen for navigation to detect OAuth callback
      oauthWindow.webContents.on('will-navigate', (event, navigationUrl) => {
        if (navigationUrl.startsWith('rotki://oauth/')) {
          event.preventDefault();
          this.sendOAuthCallback(parseToken(navigationUrl));
          oauthWindow.close();
        }
      });

      // Handle window close
      oauthWindow.on('closed', () => {
        this.logger.debug('OAuth window closed');
      });
    }
    catch (error) {
      this.logger.error('Failed to open OAuth window:', error);
    }
  }
}
